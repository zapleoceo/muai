"""VOI-10, VOI-19: разговоры и поручения не теряются при сбое доступа и выходе.

Без звука, микрофона и сети: шлюз и распознавание подменены.
"""
from __future__ import annotations

import http.client
import io
import json
import os
import queue
import threading
import time
import urllib.error
from datetime import datetime

import numpy as np
import pytest

import vera_listener.gateway_http as gw
import vera_listener.lifecycle as lifecycle_mod
import vera_listener.outbox as outbox_mod
import vera_listener.sender as snd
import vera_listener.session_file as session_mod
from vera_listener.app import Listener
from vera_listener.capture import MIC, SYSTEM
from vera_listener.command_failed import BROKEN_NOTICE, REJECTED_NOTICE
from vera_listener.command_outbox import CommandOutbox
from vera_listener.commands import CommandWatch
from vera_listener.config import Config
from vera_listener.gateway_http import ACCESS_CODES
from vera_listener.outbox import Outbox
from vera_listener.sender import Sender
from vera_listener.status import Status
from vera_listener.transcriber import Segment

PHRASE = "Вера, мне нужна помощь, срочно напиши мне"
CMD = {"command_id": "vc-1", "instruction": "напиши мне", "spoken_at": "x",
       "app": None, "window_title": None}


def _ready(box: Outbox, name: str) -> None:
    path = box.start(name, "2026-12-25T10:00:00", app="zoom.exe",
                     window_title=None, device_hint=None)
    box.append(path, 1.0, "mic", "секретная реплика")
    box.finish(path, "2026-12-25T10:01:00")


def _sender(tmp_path, post) -> tuple[Sender, Outbox]:
    box = Outbox(tmp_path / "queue")
    sender = Sender(Config(root=tmp_path, internal_secret="s"), box)
    sender.post = post
    return sender, box


def _commands(tmp_path, answers: list, status: Status | None = None):
    posted: list[dict] = []

    def post(command):
        posted.append(command)
        return answers.pop(0) if answers else (True, True, "HTTP 200")

    box = CommandOutbox(tmp_path / "queue", post, clock=lambda: 0.0,
                        notice=status.note_problem if status else None)
    return box, posted


class TestOneRuleForBothQueues:
    """П. 1: 401/403/404 — повтор с паузой у сессий так же, как у поручений."""

    @pytest.mark.parametrize("code", sorted(ACCESS_CODES))
    def test_session_waits_instead_of_failed(self, tmp_path, code):
        sender, box = _sender(tmp_path, lambda _p: (False, True, f"HTTP {code}: no"))
        _ready(box, "a")
        assert sender.flush() == (0, 1)
        assert list(box.failed_dir.iterdir()) == []
        assert sender.backoff_s > 0

    @pytest.mark.parametrize("code", sorted(ACCESS_CODES))
    def test_command_waits_instead_of_failed(self, tmp_path, code):
        box, _ = _commands(tmp_path, [(False, True, f"HTTP {code}: no")])
        box.put(CMD)
        assert box.flush() == 1
        assert list(box.failed_dir.glob("*.json")) == []

    @pytest.mark.parametrize("code", [400, 401, 403, 404, 409, 413, 422, 429, 500])
    def test_the_gateway_reply_is_judged_once_for_both(self, monkeypatch, code):
        """`post_json_body` (сессии) и `is_poison` (обе очереди) говорят одно."""
        def refuse(request, timeout):
            raise urllib.error.HTTPError(request.full_url, code, "x", {},
                                         io.BytesIO(b"body"))

        monkeypatch.setattr(gw.urllib.request, "urlopen", refuse)
        ok, retryable, info = gw.post_json("https://gw.invalid/v1/voice/session",
                                           {"Authorization": "Bearer k"}, {})
        assert not ok
        assert retryable is not gw.is_poison(info)
        assert gw.is_poison(info) is (code in {400, 413, 422})

    def test_network_and_pending_have_no_code(self):
        assert gw.http_code("URLError: <urlopen error>") is None
        assert gw.http_code("HTTP 200 accepted — шлюз ещё обрабатывает") == 200
        assert gw.http_code("HTTP 404: not found") == 404


class TestFailedComeBackOnce:
    """П. 2: отложенные из-за 401/403/404 возвращаются; без причины — остаются."""

    def _park(self, box: Outbox, name: str, code: int | None) -> None:
        _ready(box, name)
        box.park(box.ready_dir / f"{name}.jsonl", f"HTTP {code}: тело", code=code)

    def test_access_refusals_return_and_the_rest_stay(self, tmp_path):
        box = Outbox(tmp_path / "queue")
        for name, code in (("a", 401), ("b", 403), ("c", 404), ("d", 422)):
            self._park(box, name, code)
        old = box.failed_dir / "old.jsonl"          # лёг в failed до VOI-10
        old.write_text('{"kind": "header", "started_at": "x"}\n', encoding="utf-8")

        assert box.requeue_failed(ACCESS_CODES) == (3, 1)
        assert sorted(p.stem for p in box.ready()) == ["a", "b", "c"]
        assert sorted(p.name for p in box.failed_dir.iterdir()) == [
            "d.jsonl", "d.jsonl.reason", "old.jsonl"]
        # Второй запуск ничего не повторяет и ничего не удаляет.
        assert box.requeue_failed(ACCESS_CODES) == (0, 1)
        assert old.exists() and (box.failed_dir / "d.jsonl").exists()

    def test_reason_keeps_only_the_code(self, tmp_path):
        box = Outbox(tmp_path / "queue")
        self._park(box, "a", 422)
        text = (box.failed_dir / "a.jsonl.reason").read_text(encoding="utf-8")
        assert json.loads(text)["code"] == 422
        assert "тело" not in text and "секретная" not in text

    def test_broken_reason_is_not_guessed(self, tmp_path):
        box = Outbox(tmp_path / "queue")
        self._park(box, "a", 404)
        (box.failed_dir / "a.jsonl.reason").write_text("{обрыв", encoding="utf-8")
        assert box.requeue_failed(ACCESS_CODES) == (0, 1)
        assert (box.failed_dir / "a.jsonl").exists()

    def test_unknown_count_is_shown_in_the_menu(self, tmp_path):
        listener = Listener(Config(root=tmp_path, internal_secret="x"))
        (listener.outbox.failed_dir / "old.jsonl").write_text("{}", encoding="utf-8")
        assert listener.requeue_failed() == (0, 1)
        [line] = listener.status.snapshot()["problems"]
        assert "1" in line and "оставлены" in line


class TestOneSessionDoesNotHoldTheRest:
    """П. 3: сбойная сессия ждёт своей паузы, очередь идёт дальше."""

    def test_refused_session_is_skipped_and_retried_later(self, tmp_path, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(snd.time, "monotonic", lambda: now[0])
        calls: list[str] = []

        def post(payload):
            calls.append(payload["meeting_id"])
            return ((False, True, "HTTP 404: no") if calls[-1] == "a"
                    else (True, True, "HTTP 200"))

        sender, box = _sender(tmp_path, post)
        for name in ("a", "b", "c"):
            _ready(box, name)
        assert sender.flush() == (2, 1) and calls == ["a", "b", "c"]
        assert sender.flush() == (0, 1) and calls == ["a", "b", "c"]
        now[0] += sender.backoff_s
        sender.post = lambda _p: (True, True, "HTTP 200")
        assert sender.flush() == (1, 0)

    def test_timeout_on_one_session_lets_the_next_go_first(self, tmp_path):
        calls: list[str] = []

        def post(payload):
            calls.append(payload["meeting_id"])
            return ((False, True, "TimeoutError: timed out") if calls[-1] == "a"
                    else (True, True, "HTTP 200"))

        sender, box = _sender(tmp_path, post)
        _ready(box, "a")
        _ready(box, "b")
        assert sender.flush() == (0, 2) and calls == ["a"]    # сеть: проход кончился
        assert sender.flush() == (1, 1) and calls == ["a", "b"]


class _Transcriber:
    def __init__(self, text: str, gate: threading.Event | None = None):
        self.text = text
        self.gate = gate

    def transcribe(self, pcm: bytes, track: str = "") -> list[Segment]:
        if self.gate is not None:
            self.gate.wait(10)
        return [Segment(at=0.0, end=4.0, text=self.text)]


def _pcm() -> bytes:
    return np.zeros(16_000 * 4, dtype=np.int16).tobytes()


def _listener(tmp_path, transcriber, *, system_speech: bool) -> Listener:
    listener = Listener(Config(root=tmp_path, internal_secret="x"))
    listener.transcriber = transcriber
    listener.commands.post = lambda _c: pytest.fail("при остановке ничего не шлём")
    listener.segmenter.feed(0.0, MIC, True, app="zoom.exe", window_title="Созвон")
    listener._ensure_open()
    watch = listener._watches[listener.session]
    for i in range(80):
        watch.hear(MIC, i * 0.5, 0.5, False)
        watch.hear(SYSTEM, i * 0.5, 0.5, system_speech)
    return listener


def _saved(listener: Listener) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in listener.commands.ready()]


class TestStopKeepsCommands:
    """П. 4: stop() ждёт распознавание с пределом; ждущее вердикта — на диск."""

    def test_stop_waits_for_the_recognition_queue(self, tmp_path):
        listener = _listener(tmp_path, _Transcriber(PHRASE), system_speech=False)
        listener.start_worker()
        listener.jobs.put(("chunk", listener.session, MIC, 1.0, _pcm(), None))
        listener.stop()
        assert not listener._worker.is_alive()
        [command] = _saved(listener)
        assert command["guard"] == "own" and "blind" not in command["doubts"]

    def test_command_waiting_for_a_verdict_is_saved_and_sent_once(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(lifecycle_mod, "STOP_DRAIN_S", 0.2)
        gate = threading.Event()
        listener = _listener(tmp_path, _Transcriber(PHRASE, gate), system_speech=True)
        watch = listener._watches[listener.session]
        # Динамики звучали, системный звук ещё не распознан — вердикт «ждать».
        watch.on_segment(MIC, 10.0, 14.0, PHRASE)
        watch.chunk_done(MIC, 15.0)
        assert listener.commands.ready() == []
        listener.start_worker()
        listener.jobs.put(("chunk", listener.session, MIC, 16.0, _pcm(), None))

        listener.stop()                                  # распознавание висит
        [command] = _saved(listener)
        assert command["guard"] == "blind" and "blind" in command["doubts"]
        assert command["instruction"] == "срочно напиши мне"

        gate.set()                                       # поток дорабатывает кусок
        listener._worker.join(5)
        assert len(_saved(listener)) == 1, "вторая копия не появилась"

        posted: list[dict] = []
        again = CommandOutbox(tmp_path / "queue",
                              lambda c: posted.append(c) or (True, True, "HTTP 200"))
        assert again.flush() == 0
        assert [c["command_id"] for c in posted] == [command["command_id"]]
        third = CommandOutbox(tmp_path / "queue", lambda c: pytest.fail("повтор"))
        assert third.flush() == 0

    def test_echo_is_not_saved_on_stop(self, tmp_path):
        listener = _listener(tmp_path, _Transcriber(PHRASE), system_speech=True)
        watch = listener._watches[listener.session]
        for i in range(80, 120):                     # окно сверки текста — 30 с
            watch.hear(SYSTEM, i * 0.5, 0.5, True)
        watch.system.transcribed(0.0, 60.0, [(10.0, PHRASE)])
        watch.on_segment(MIC, 10.2, 14.0, PHRASE)
        listener.stop()
        assert listener.commands.ready() == []

    def test_second_stop_does_nothing(self, tmp_path):
        listener = _listener(tmp_path, _Transcriber(PHRASE), system_speech=True)
        listener._watches[listener.session].on_segment(MIC, 10.0, 14.0, PHRASE)
        listener.stop()
        listener.stop()
        assert len(listener.commands.ready()) == 1


class TestRejectedBodyIsVisible:
    """П. 5: 400/413/422 — строка в меню без текста поручения."""

    @pytest.mark.parametrize("code", [400, 413, 422])
    def test_rejected_command_shows_a_line(self, tmp_path, code):
        status = Status()
        answer = (False, False, f"HTTP {code}: {{'input': 'напиши мне'}}")
        box, _ = _commands(tmp_path, [answer], status)
        box.put(CMD)
        assert box.flush() == 0
        [line] = status.snapshot()["problems"]
        assert f"HTTP {code}" in line and "1" in line
        assert "напиши" not in line
        assert REJECTED_NOTICE in status.problems

    def test_rejected_session_shows_a_line(self, tmp_path):
        listener = Listener(Config(root=tmp_path, internal_secret="x"))
        listener.sender.post = lambda _p: (False, False, "HTTP 422: секретная реплика")
        _ready(listener.outbox, "a")
        listener.sender.flush()
        listener._note_rejected_sessions()
        [line] = listener.status.snapshot()["problems"]
        assert "HTTP 422" in line and "секретная" not in line
        assert (listener.outbox.failed_dir / "a.jsonl").exists()

    def test_access_refusal_is_not_shown_as_rejected(self, tmp_path):
        status = Status()
        box, _ = _commands(tmp_path, [(False, True, "HTTP 401: key")], status)
        box.put(CMD)
        box.flush()
        assert status.snapshot()["problems"] == []


# --- Доработка №1 после проверки PR #956: замечания 1–6 и «заодно» ----------


class TestPassesTakeSessionsByDueTime:
    """Замечание 2: сбойная сессия не встаёт первой в каждом проходе."""

    def test_a_slow_timeout_does_not_starve_the_rest(self, tmp_path, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(snd.time, "monotonic", lambda: now[0])
        calls: list[str] = []

        def post(payload):
            calls.append(payload["meeting_id"])
            now[0] += 60.0                          # таймаут длится минуту
            if calls[-1] == "a":
                return (False, True, "TimeoutError: timed out")
            return (True, True, "HTTP 200")

        sender, box = _sender(tmp_path, post)
        for name in ("a", "b", "c"):
            _ready(box, name)
        for _ in range(12):
            sender.flush()
            now[0] += sender.config.send_interval_s
        assert "b" in calls and "c" in calls
        assert calls.index("b") == 1 and calls.index("c") == 2
        assert [p.stem for p in box.ready()] == ["a"]

    def test_all_timing_out_take_turns(self, tmp_path, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(snd.time, "monotonic", lambda: now[0])
        calls: list[str] = []

        def post(payload):
            calls.append(payload["meeting_id"])
            now[0] += 60.0
            return (False, True, "TimeoutError: timed out")

        sender, box = _sender(tmp_path, post)
        for name in ("a", "b", "c"):
            _ready(box, name)
        for _ in range(3):
            sender.flush()
            now[0] += sender.config.send_backoff_max_s
        assert calls == ["a", "b", "c"]

    def test_bad_status_line_is_the_network(self, monkeypatch):
        def broken(request, timeout):
            raise http.client.BadStatusLine("garbage")

        monkeypatch.setattr(gw.urllib.request, "urlopen", broken)
        ok, retryable, info = gw.post_json("https://gw.invalid/v1/voice/session",
                                           {"Authorization": "Bearer k"}, {})
        assert (ok, retryable) == (False, True)
        assert gw.http_code(info) is None and not gw.is_poison(info)


BROKEN = {
    "not-utf8": b'{"kind": "header", "started_at": "\xff\xfe"}\n',
    "list": b"[]\n",
    "number": b"5\n",
    "no-started-at": (b'{"kind": "header"}\n'
                      b'{"kind": "u", "at": 1.0, "stream": "mic", "text": "x"}\n'),
    "bad-part": (b'{"kind": "header", "started_at": "2026-12-25T10:00:00", '
                 b'"part": "x"}\n'
                 b'{"kind": "u", "at": 1.0, "stream": "mic", "text": "x"}\n'),
}


class TestBrokenFileIsSetAside:
    """Замечание 3: повреждённый файл — в failed/ с причиной, очередь идёт."""

    @pytest.mark.parametrize("kind", sorted(BROKEN))
    def test_broken_ready_file_does_not_stop_the_queue(self, tmp_path, kind):
        posted: list[str] = []
        sender, box = _sender(
            tmp_path, lambda p: posted.append(p["meeting_id"]) or (True, True, "HTTP 200"))
        (box.ready_dir / "a.jsonl").write_bytes(BROKEN[kind])
        _ready(box, "b")
        assert sender.flush() == (1, 0) and posted == ["b"]
        assert (box.failed_dir / "a.jsonl").read_bytes() == BROKEN[kind]
        reason = json.loads((box.failed_dir / "a.jsonl.reason").read_text("utf-8"))
        assert reason["code"] is None and "повреждён" in reason["kind"]
        # Причина есть — это не «без причины», и обратно файл не едет.
        assert box.requeue_failed(ACCESS_CODES) == (0, 0)
        assert (box.failed_dir / "a.jsonl").exists()

    @pytest.mark.parametrize("kind", sorted(BROKEN))
    def test_broken_open_file_does_not_stop_recover(self, tmp_path, kind):
        dead = Outbox(tmp_path / "queue")
        orphan = dead.start("b", "2026-12-25T10:00:00", app=None,
                            window_title=None, device_hint=None)
        dead.append(orphan, 1.0, "mic", "брошенная сессия")
        broken = dead.open_dir / "a.jsonl"
        broken.write_bytes(BROKEN[kind])
        for path in (orphan, broken):
            os.utime(path, (time.time() - 600, time.time() - 600))

        fresh = Outbox(tmp_path / "queue")
        assert [p.name for p in fresh.recover()] == ["b.jsonl"]
        assert (fresh.failed_dir / "a.jsonl").read_bytes() == BROKEN[kind]
        assert list(fresh.open_dir.iterdir()) == []

    def test_unreadable_ready_file_waits_and_the_rest_go(self, tmp_path, monkeypatch):
        posted: list[str] = []
        sender, box = _sender(
            tmp_path, lambda p: posted.append(p["meeting_id"]) or (True, True, "HTTP 200"))
        _ready(box, "a")
        _ready(box, "b")
        real = session_mod.load_payload

        def locked(path):
            if path.stem == "a":
                raise PermissionError(13, "занят")
            return real(path)

        monkeypatch.setattr(snd, "load_payload", locked)
        assert sender.flush() == (1, 1) and posted == ["b"]
        assert [p.stem for p in box.ready()] == ["a"]        # не удалён, не отложен
        assert list(box.failed_dir.iterdir()) == []

    def test_startup_survives_a_failing_recover(self, tmp_path):
        class Started(Exception):
            pass

        listener = Listener(Config(root=tmp_path, internal_secret="x"))
        steps: list[str] = []

        def recover():
            raise RuntimeError("сломалось")

        def capture_start():
            raise Started

        listener.outbox.recover = recover
        listener.requeue_failed = lambda: steps.append("requeue")
        listener.capture.start = capture_start
        with pytest.raises(Started):
            listener.run()
        assert steps == ["requeue"]

    def test_park_does_not_overwrite_a_namesake(self, tmp_path):
        box = Outbox(tmp_path / "queue")
        _ready(box, "a")
        box.park(box.ready_dir / "a.jsonl", "HTTP 422: x", code=422)
        _ready(box, "a")
        second = box.park(box.ready_dir / "a.jsonl", "HTTP 401: x", code=401)
        assert second.name == "a-2.jsonl"
        assert sorted(p.name for p in box.failed_dir.iterdir()) == [
            "a-2.jsonl", "a-2.jsonl.reason", "a.jsonl", "a.jsonl.reason"]
        assert box.requeue_failed(ACCESS_CODES) == (1, 0)
        assert [p.name for p in box.ready()] == ["a-2.jsonl"]


class TestRequeueSkipsOnlyTheBadFile:
    """Замечание 4: ошибка одного файла в failed/ не срывает запуск."""

    def _park(self, box: Outbox, name: str, code: int) -> None:
        _ready(box, name)
        box.park(box.ready_dir / f"{name}.jsonl", f"HTTP {code}: x", code=code)

    def test_locked_file_is_skipped(self, tmp_path, monkeypatch):
        box = Outbox(tmp_path / "queue")
        self._park(box, "a", 401)
        self._park(box, "b", 403)
        real = os.replace

        def replace(src, dst):
            if os.path.basename(str(src)) == "a.jsonl":
                raise PermissionError(13, "занят")
            return real(src, dst)

        monkeypatch.setattr(outbox_mod.os, "replace", replace)
        assert box.requeue_failed(ACCESS_CODES) == (1, 0)
        assert [p.stem for p in box.ready()] == ["b"]
        assert (box.failed_dir / "a.jsonl").exists()
        assert (box.failed_dir / "a.jsonl.reason").exists()

    @pytest.mark.parametrize("reason", ['{"code": []}', '{"code": "401"}', "[]",
                                        '{"code": true}'])
    def test_bad_reason_is_not_guessed(self, tmp_path, reason):
        box = Outbox(tmp_path / "queue")
        self._park(box, "a", 401)
        self._park(box, "b", 404)
        (box.failed_dir / "a.jsonl.reason").write_text(reason, encoding="utf-8")
        assert box.requeue_failed(ACCESS_CODES) == (1, 1)
        assert (box.failed_dir / "a.jsonl").exists()
        assert [p.stem for p in box.ready()] == ["b"]


class _FastQueue(queue.Queue):
    """Поток распознавания просыпается раз в 50 мс, а не раз в секунду."""

    def get(self, block=True, timeout=None):
        return super().get(block, None if timeout is None else min(timeout, 0.05))


class TestStopKeepsTheLastPhrase:
    """Замечание 5: хвост записи попадает в очередь до того, как поток выйдет."""

    def test_tail_of_the_recording_is_recognised(self, tmp_path):
        heard: list[int] = []

        class Transcriber(_Transcriber):
            def transcribe(self, pcm, track=""):
                heard.append(len(pcm))
                return super().transcribe(pcm, track)

        listener = _listener(tmp_path, Transcriber(PHRASE), system_speech=False)
        listener.jobs = _FastQueue()
        listener.start_worker()
        listener.recorders[MIC].add(_pcm(), True, 20.0)   # хвост ещё в памяти
        # Стоп уже поднят, очередь пуста: прежний поток здесь выходил.
        listener._stop.set()
        time.sleep(0.3)
        assert listener._worker.is_alive()
        listener.stop()
        assert not listener._worker.is_alive()
        assert heard, "хвост записи распознан"
        [command] = _saved(listener)
        assert command["instruction"] == "срочно напиши мне"

    def test_worker_ends_on_the_mark(self, tmp_path):
        listener = _listener(tmp_path, _Transcriber(PHRASE), system_speech=False)
        listener.jobs = _FastQueue()
        listener.start_worker()
        listener.jobs.put(lifecycle_mod.STOP_JOB)
        listener._worker.join(2)
        assert not listener._worker.is_alive()


def _full_disk_once():
    fails = [OSError(28, "No space left on device")]

    def maybe_fail() -> None:
        if fails:
            raise fails.pop()

    return maybe_fail


class TestFullDisk:
    """Замечание 6: ошибка записи одного поручения не теряет другие."""

    def test_suspend_keeps_trying_the_rest(self, tmp_path):
        listener = _listener(tmp_path, _Transcriber(PHRASE), system_speech=True)
        watch = listener._watches[listener.session]
        watch.on_segment(MIC, 10.0, 14.0, PHRASE)
        watch.on_segment(MIC, 30.0, 34.0, "Вера, мне нужна помощь, позвони Ане")
        watch.chunk_done(MIC, 35.0)
        assert listener.commands.ready() == []           # оба ждут вердикта
        fail = _full_disk_once()
        real = listener.commands.put

        def put(command, wav=None):
            fail()
            return real(command, wav)

        listener.commands.put = put
        listener.stop()                                  # исключение не выходит
        [command] = _saved(listener)
        assert command["instruction"] == "позвони Ане"
        assert watch.unsaved == 1

    def test_failed_write_is_not_taken_for_a_duplicate(self):
        delivered: list[dict] = []
        fail = _full_disk_once()

        def deliver(command):
            fail()
            delivered.append(command)

        watch = CommandWatch("s-1", datetime.now().astimezone(), deliver)
        for i in range(80):
            watch.hear(MIC, i * 0.5, 0.5, False)
            watch.hear(SYSTEM, i * 0.5, 0.5, False)
        watch.on_segment(MIC, 10.0, 14.0, PHRASE)
        watch.chunk_done(MIC, 15.0)                      # запись не удалась
        assert delivered == [] and watch.commands_queued == 0
        watch.tick()                                     # следующий такт
        assert [c["instruction"] for c in delivered] == ["срочно напиши мне"]
        watch.tick()
        assert len(delivered) == 1 and watch.commands_queued == 1


BROKEN_COMMANDS = {
    "empty": b"",
    "half": '{"command_id": "a", "instruction": "нап'.encode(),
    "half-letter": '{"command_id": "a", "instruction": "н'.encode()[:-1],
    "not-utf8": b'{"command_id": "\xff\xfe"}',
    "list": b"[]",
    "number": b"5",
}


class TestBrokenCommandIsSetAside:
    """Повреждённый файл поручения не держит следующие и не пропадает."""

    def _broken(self, box: CommandOutbox, data: bytes, age_s: float = 600.0):
        path = box.ready_dir / "a.json"
        path.write_bytes(data)
        os.utime(path, (time.time() - age_s, time.time() - age_s))
        return path

    @pytest.mark.parametrize("kind", sorted(BROKEN_COMMANDS))
    def test_the_next_command_goes(self, tmp_path, kind):
        status = Status()
        box, posted = _commands(tmp_path, [], status)
        self._broken(box, BROKEN_COMMANDS[kind])
        box.put(CMD)
        assert box.flush() == 0 and posted == [CMD]
        [kept] = box.failed_dir.iterdir()
        assert kept.read_bytes() == BROKEN_COMMANDS[kind]
        assert "поручений: 1" in status.problems[BROKEN_NOTICE]

    def test_kept_for_good_counted_after_restart_and_never_overwritten(self, tmp_path):
        box, _ = _commands(tmp_path, [])
        for data in (b"", b"5"):
            self._broken(box, data, age_s=30 * 86400.0)
            box.flush()
        box.flush()                                      # уборка старых прошла
        status = Status()
        again, _ = _commands(tmp_path, [], status)
        again.flush()
        assert sorted(p.read_bytes() for p in again.failed_dir.iterdir()) == [b"", b"5"]
        assert "поручений: 2" in status.problems[BROKEN_NOTICE]
        for path in again.failed_dir.iterdir():
            path.unlink()
        again.flush()
        assert BROKEN_NOTICE not in status.problems

    @pytest.mark.parametrize("kind", ["empty", "half", "half-letter"])
    def test_a_file_being_written_waits_and_goes_when_complete(self, tmp_path, kind):
        now = [0.0]
        posted: list[dict] = []
        box = CommandOutbox(tmp_path / "queue",
                            lambda c: posted.append(c) or (True, True, "HTTP 200"),
                            clock=lambda: now[0])
        path = self._broken(box, BROKEN_COMMANDS[kind], age_s=0.0)
        box.put(CMD)
        assert box.flush() == 1 and posted == [CMD]
        assert path.exists() and list(box.failed_dir.iterdir()) == []
        assert 0 < box.backoff_s <= 60
        path.write_text(json.dumps({**CMD, "command_id": "a"}), encoding="utf-8")
        now[0] += 60
        assert box.flush() == 0 and posted[1]["command_id"] == "a"

    @pytest.mark.parametrize("broken", [False, True])
    def test_a_locked_file_waits_and_the_rest_go(self, tmp_path, monkeypatch, broken):
        """Занят при чтении или при переносе: остаётся на месте, очередь идёт."""
        box, posted = _commands(tmp_path, [])
        path = self._broken(box, b"" if broken else b'{"command_id": "a"}')
        box.put(CMD)
        name = "replace" if broken else "read_bytes"
        owner = os if broken else type(path)
        real = getattr(owner, name)

        def locked(src, *args):
            if os.path.basename(str(src)) == "a.json":
                raise PermissionError(13, "занят")
            return real(src, *args)

        monkeypatch.setattr(owner, name, locked)
        assert box.flush() == 1 and posted == [CMD]
        assert path.exists() and list(box.failed_dir.iterdir()) == []
