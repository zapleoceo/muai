"""VOI-10, VOI-19: разговоры и поручения не теряются при сбое доступа и выходе.

Без звука, микрофона и сети: шлюз и распознавание подменены.
"""
from __future__ import annotations

import io
import json
import threading
import urllib.error

import numpy as np
import pytest

import vera_listener.app as app_mod
import vera_listener.sender as snd
from vera_listener.app import Listener
from vera_listener.capture import MIC, SYSTEM
from vera_listener.command_outbox import REJECTED_NOTICE, CommandOutbox
from vera_listener.config import Config
from vera_listener.outbox import Outbox
from vera_listener.sender import ACCESS_CODES, Sender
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

        monkeypatch.setattr(snd.urllib.request, "urlopen", refuse)
        ok, retryable, info = snd.post_json("https://gw.invalid/v1/voice/session",
                                            {"Authorization": "Bearer k"}, {})
        assert not ok
        assert retryable is not snd.is_poison(info)
        assert snd.is_poison(info) is (code in {400, 413, 422})

    def test_network_and_pending_have_no_code(self):
        assert snd.http_code("URLError: <urlopen error>") is None
        assert snd.http_code("HTTP 200 accepted — шлюз ещё обрабатывает") == 200
        assert snd.http_code("HTTP 404: not found") == 404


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
        monkeypatch.setattr(app_mod, "STOP_DRAIN_S", 0.2)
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
