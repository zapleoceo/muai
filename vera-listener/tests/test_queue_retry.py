"""Этап 8 пульта: одна реализация паузы повтора на три очереди.

`disk_queue.RetrySchedule` сам по себе, порядок отправки каждой очереди,
испорченный файл клипа, остановка во время паузы и журнал без текстов речи.
"""
from __future__ import annotations

import logging
import os
import threading
import time

import pytest

from vera_listener import command_outbox
from vera_listener.app import Listener
from vera_listener.command_outbox import CommandOutbox
from vera_listener.config import Config
from vera_listener.disk_queue import RetrySchedule
from vera_listener.outbox import Outbox
from vera_listener.sender import Sender

SPOKEN = "секретная реплика про отчёт"
WAV = b"RIFF\x00\x00\x00\x00WAVEdata"
OK = (True, True, "HTTP 200")
DOWN = (False, True, "URLError: down")


def _ready(box: Outbox, name: str) -> None:
    path = box.start(name, "2026-12-26T10:00:00", app="zoom.exe",
                     window_title=None, device_hint=None)
    box.append(path, 1.0, "mic", SPOKEN)
    box.finish(path, "2026-12-26T10:01:00")


def _command(name: str) -> dict:
    return {"command_id": name, "instruction": SPOKEN, "spoken_at": "x",
            "app": None, "window_title": None}


def _until(check, limit_s: float = 5.0) -> None:
    end = time.monotonic() + limit_s
    while not check():
        assert time.monotonic() < end, "не дождался"
        time.sleep(0.01)


class TestRetrySchedule:
    def test_pause_doubles_up_to_the_limit(self):
        retry = RetrySchedule(2.0, 5.0)
        assert [retry.pause("a", 100.0) for _ in range(4)] == [2.0, 4.0, 5.0, 5.0]
        assert retry.due("a") == 105.0 and retry.waiting("a", 104.0)
        assert not retry.waiting("a", 105.0)

    def test_each_key_has_its_own_pause(self):
        retry = RetrySchedule(2.0, 60.0)
        retry.pause("a", 0.0)
        retry.pause("a", 0.0)
        assert retry.pause("b", 10.0) == 2.0
        assert retry.soonest(default=-1.0) == 4.0 and "b" in retry

    def test_forget_and_keep_only(self):
        retry = RetrySchedule(1.0, 8.0)
        for key in ("a", "b", "c"):
            retry.pause(key, 0.0)
        retry.forget("a")
        assert "a" not in retry and "b" in retry and "c" in retry
        retry.keep_only({"b"})
        assert "a" not in retry and "c" not in retry and "b" in retry
        assert retry.due("a", default=7.0) == 7.0
        assert retry.pause("a", 0.0) == 1.0          # забытая начинает заново
        assert RetrySchedule(1.0, 8.0).soonest(default=3.0) == 3.0


class TestOrder:
    def test_sessions_new_ones_by_name(self, tmp_path):
        posted: list[str] = []
        box = Outbox(tmp_path / "queue")
        sender = Sender(Config(root=tmp_path, internal_secret="s"), box)
        sender.post = lambda p: posted.append(p["meeting_id"]) or OK
        for name in ("c", "a", "b"):
            _ready(box, name)
        sender.flush()
        assert posted == ["a", "b", "c"]

    def test_commands_by_write_time_not_by_name(self, tmp_path):
        posted: list[str] = []
        box = CommandOutbox(tmp_path / "queue",
                            lambda c: posted.append(c["command_id"]) or OK,
                            clock=lambda: 0.0)
        for name, age in (("vc-b", 20), ("vc-a", 10)):
            path = box.put(_command(name))
            os.utime(path, (time.time() - age, time.time() - age))
        box.flush()
        assert posted == ["vc-b", "vc-a"]

    def test_clips_by_name(self, tmp_path):
        uploaded: list[str] = []
        box = CommandOutbox(tmp_path / "queue", lambda c: OK, clock=lambda: 0.0,
                            upload=lambda i, b: uploaded.append(i) or OK)
        for name in ("vc-b", "vc-a"):
            box.audio.wav(name).write_bytes(WAV)
            box.audio.marker(name).write_bytes(b"")
        box.flush()
        assert uploaded == ["vc-a", "vc-b"]


def test_clip_marker_without_its_clip_is_dropped_and_the_next_goes(tmp_path):
    uploaded: list[str] = []
    box = CommandOutbox(tmp_path / "queue", lambda c: OK, clock=lambda: 0.0,
                        upload=lambda i, b: uploaded.append(i) or OK)
    box.audio.marker("vc-a").write_bytes(b"")              # клип пропал с диска
    box.audio.wav("vc-b").write_bytes(WAV)
    box.audio.marker("vc-b").write_bytes(b"")
    assert box.flush() == 0 and uploaded == ["vc-b"]
    assert list(box.ready_dir.iterdir()) == []


class TestStopDuringPause:
    def test_session_thread_stops_at_once_and_keeps_the_file(self, tmp_path):
        listener = Listener(Config(root=tmp_path, internal_secret="x"))
        calls: list[dict] = []
        listener.sender.post = lambda p: calls.append(p) or DOWN
        _ready(listener.outbox, "a")
        thread = threading.Thread(target=listener._send, daemon=True)
        thread.start()
        _until(lambda: calls)
        listener._stop.set()                 # пауза — 30 с, стоп будит сразу
        thread.join(2)
        assert not thread.is_alive() and len(calls) == 1
        assert [p.stem for p in listener.outbox.ready()] == ["a"]
        assert list(listener.outbox.failed_dir.iterdir()) == []

    def test_command_thread_ends_after_its_pause_and_keeps_the_file(
            self, tmp_path, monkeypatch):
        """Отличие: поток поручений ждёт свою паузу (до 60 с), стоп его не будит."""
        monkeypatch.setattr(command_outbox, "RETRY_FIRST_S", 0.2)
        calls: list[dict] = []
        box = CommandOutbox(tmp_path / "queue", lambda c: calls.append(c) or DOWN)
        box.put(_command("vc-1"))
        stop = threading.Event()
        thread = threading.Thread(target=box.run, args=(stop,), daemon=True)
        thread.start()
        _until(lambda: calls)
        stop.set()
        thread.join(2)
        assert not thread.is_alive()
        assert [p.stem for p in box.ready()] == ["vc-1"]
        assert list(box.failed_dir.iterdir()) == []


LEVELS = pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])


@LEVELS
def test_reply_text_of_a_paused_session_stays_out_of_the_log(tmp_path, caplog, level):
    """Ответ шлюза может цитировать реплику: в журнал идёт только код."""
    box = Outbox(tmp_path / "queue")
    sender = Sender(Config(root=tmp_path, internal_secret="s"), box)
    sender.post = lambda p: (False, True, f"HTTP 503: {SPOKEN}")
    _ready(box, "a")
    with caplog.at_level(level):
        assert sender.flush() == (0, 1)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "HTTP 503" in text
    assert SPOKEN not in text


@LEVELS
@pytest.mark.parametrize("code", [503, 422])                # пауза и commands-failed/
def test_reply_text_about_a_command_stays_out_of_the_log(tmp_path, caplog, level, code):
    box = CommandOutbox(tmp_path / "queue", clock=lambda: 0.0,
                        post=lambda c: (False, code == 503, f"HTTP {code}: {SPOKEN}"))
    with caplog.at_level(level):
        box.put(_command("vc-1"))
        assert box.flush() == (1 if code == 503 else 0)
    assert len(list(box.failed_dir.iterdir())) == (0 if code == 503 else 1)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert f"HTTP {code}" in text
    assert SPOKEN not in text


def test_pause_keeps_growing_while_the_sent_file_cannot_be_deleted(tmp_path, monkeypatch):
    """Шлюз принял, файл занят: повторы реже и реже, а не с первой паузой каждый раз."""
    now = [1000.0]
    monkeypatch.setattr("vera_listener.sender.time.monotonic", lambda: now[0])
    box = Outbox(tmp_path / "queue")
    sender = Sender(Config(root=tmp_path, internal_secret="s",
                           send_interval_s=30.0, send_backoff_max_s=900.0), box)
    sender.post = lambda p: OK
    _ready(box, "a")

    def busy(_path):
        raise PermissionError(13, "занят")

    monkeypatch.setattr(box, "drop", busy)
    pauses = []
    for _ in range(3):
        assert sender.flush() == (0, 1)
        pauses.append(sender.backoff_s)
        now[0] += sender.backoff_s
    assert pauses == [30.0, 60.0, 120.0]


@LEVELS
def test_spoken_text_never_reaches_the_log(tmp_path, caplog, level):
    """INFO — по умолчанию, DEBUG — с `--verbose`."""
    sessions = Outbox(tmp_path / "queue")
    sender = Sender(Config(root=tmp_path, internal_secret="s"), sessions)
    answers = [DOWN, (False, False, f"HTTP 422: {{'input': '{SPOKEN}'}}")]
    sender.post = lambda p: answers.pop(0)
    commands = CommandOutbox(
        tmp_path / "queue", lambda c: (False, False, f"HTTP 422: {SPOKEN}"),
        upload=lambda i, b: (False, True, f"HTTP 503: {SPOKEN}"), clock=lambda: 0.0)
    with caplog.at_level(level):
        _ready(sessions, "a")
        _ready(sessions, "b")
        sender.flush()
        sender.flush()
        commands.put(_command("vc-1"))
        commands.audio.wav("vc-2").write_bytes(WAV)
        commands.audio.marker("vc-2").write_bytes(b"")
        commands.flush()
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "HTTP 422" in text and "HTTP 503" in text
    assert SPOKEN not in text and "отчёт" not in text
