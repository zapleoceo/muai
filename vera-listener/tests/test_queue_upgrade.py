"""Этап 8 пульта: после обновления уходит то, что накопила прежняя версия.

Файлы ниже записаны байтами, как их оставлял слушатель до общего модуля
`disk_queue`: формат, имена и папки не менялись. Здесь же — обрыв между
ответом сервера и удалением файла: запись не теряется, а уходит повторно.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from vera_listener.command_outbox import CommandOutbox
from vera_listener.config import Config
from vera_listener.outbox import Outbox
from vera_listener.sender import Sender

SPOKEN = "проверь отчёт за пятницу"
WAV = b"RIFF\x00\x00\x00\x00WAVEdata"
OK = (True, True, "HTTP 200")

#: Сессия без `meeting_id` и `part` — так писали версии до склейки встреч.
OLD_SESSION = (
    b'{"kind": "header", "started_at": "2026-08-25T10:00:00", "app": "zoom.exe",'
    b' "window_title": null, "device_hint": null}\n'
    + json.dumps({"kind": "u", "at": 1.0, "stream": "mic", "text": SPOKEN},
                 ensure_ascii=False).encode() + b"\n"
    + b'{"kind": "footer", "ended_at": "2026-08-25T10:01:00"}\n')
OLD_COMMAND = {"command_id": "vc-old", "instruction": SPOKEN, "spoken_at": "x",
               "app": None, "window_title": None}


def _sender(tmp_path, post) -> tuple[Sender, Outbox]:
    box = Outbox(tmp_path / "queue")
    sender = Sender(Config(root=tmp_path, internal_secret="s"), box)
    sender.post = post
    return sender, box


def _commands(tmp_path, posted: list, uploaded: list | None = None) -> CommandOutbox:
    def upload(command_id, body):
        uploaded.append((command_id, body))
        return (True, True, "HTTP 204")

    return CommandOutbox(tmp_path / "queue", lambda c: posted.append(c) or OK,
                         upload=None if uploaded is None else upload,
                         clock=lambda: 0.0)


class TestOldFilesGo:
    def test_ready_session(self, tmp_path):
        (tmp_path / "queue" / "ready").mkdir(parents=True)
        (tmp_path / "queue" / "ready" / "s-old.jsonl").write_bytes(OLD_SESSION)
        posted: list[dict] = []
        sender, box = _sender(tmp_path, lambda p: posted.append(p) or OK)
        assert sender.flush() == (1, 0)
        [payload] = posted
        assert (payload["meeting_id"], payload["part"]) == ("s-old", 1)
        assert payload["utterances"] == [{"at": 1.0, "stream": "mic", "text": SPOKEN}]
        assert payload["ended_at"] == "2026-08-25T10:01:00"
        assert box.ready() == []

    def test_open_session_left_by_a_crash(self, tmp_path):
        open_dir = tmp_path / "queue" / "open"
        open_dir.mkdir(parents=True)
        path = open_dir / "s-old.jsonl"
        path.write_bytes(OLD_SESSION.rsplit(b'{"kind": "footer"', 1)[0])
        _age(path, 600)
        posted: list[dict] = []
        sender, box = _sender(tmp_path, lambda p: posted.append(p) or OK)
        assert [p.name for p in box.recover()] == ["s-old.jsonl"]
        assert sender.flush() == (1, 0)
        assert posted[0]["ended_at"] == "2026-08-25T10:00:01"

    def test_command(self, tmp_path):
        ready = tmp_path / "queue" / "commands"
        ready.mkdir(parents=True)
        (ready / "vc-old.json").write_text(json.dumps(OLD_COMMAND, ensure_ascii=False),
                                           encoding="utf-8")
        posted: list[dict] = []
        assert _commands(tmp_path, posted).flush() == 0
        assert posted == [OLD_COMMAND] and list(ready.iterdir()) == []

    def test_command_with_its_clip(self, tmp_path):
        ready = tmp_path / "queue" / "commands"
        ready.mkdir(parents=True)
        command = {**OLD_COMMAND, "audio": {"format": "wav", "bytes": len(WAV)}}
        (ready / "vc-old.json").write_text(json.dumps(command), encoding="utf-8")
        (ready / "vc-old.wav").write_bytes(WAV)
        posted: list[dict] = []
        uploaded: list = []
        _commands(tmp_path, posted, uploaded).flush()
        assert posted == [command] and uploaded == [("vc-old", WAV)]
        assert list(ready.iterdir()) == []

    def test_clip_of_a_delivered_command(self, tmp_path):
        ready = tmp_path / "queue" / "commands"
        ready.mkdir(parents=True)
        (ready / "vc-old.wav").write_bytes(WAV)
        (ready / "vc-old.audio-pending").write_bytes(b"")
        posted: list[dict] = []
        uploaded: list = []
        _commands(tmp_path, posted, uploaded).flush()
        assert posted == [] and uploaded == [("vc-old", WAV)]
        assert list(ready.iterdir()) == []


class TestCrashBetweenSendAndDelete:
    """Сервер ответил «принято», файл удалить не успели: запись уходит снова."""

    def test_session(self, tmp_path, monkeypatch):
        posted: list[str] = []
        sender, box = _sender(tmp_path, lambda p: posted.append(p["meeting_id"]) or OK)
        box.ready_dir.joinpath("a.jsonl").write_bytes(OLD_SESSION)

        def crash(_path):
            raise PermissionError(13, "занят")

        monkeypatch.setattr(box, "drop", crash)
        assert sender.flush() == (0, 1) and posted == ["a"]
        again, _ = _sender(tmp_path, lambda p: posted.append(p["meeting_id"]) or OK)
        assert again.flush() == (1, 0) and posted == ["a", "a"]

    def test_command(self, tmp_path, monkeypatch):
        posted: list[dict] = []
        box = _commands(tmp_path, posted)
        path = box.put(OLD_COMMAND)
        _locked(monkeypatch, path, "unlink")
        assert box.flush() == 1 and path.exists()
        monkeypatch.undo()
        assert _commands(tmp_path, posted).flush() == 0
        # Тот же command_id дважды: повтор гасит сервер, поручение не теряется.
        assert [c["command_id"] for c in posted] == ["vc-old", "vc-old"]

    def test_clip(self, tmp_path, monkeypatch):
        posted: list[dict] = []
        uploaded: list = []
        box = _commands(tmp_path, posted, uploaded)
        box.put({**OLD_COMMAND, "audio": {"format": "wav"}}, WAV)
        _locked(monkeypatch, box.audio.wav("vc-old"), "unlink")
        # Отличие очереди клипов: сбой удаления выходит из всего прохода
        # (см. таблицу в PR); клип и метка при этом остаются на диске.
        with pytest.raises(PermissionError):
            box.flush()
        assert box.audio.marker("vc-old").exists()
        monkeypatch.undo()
        _commands(tmp_path, posted, uploaded).flush()
        assert len(posted) == 1 and uploaded == [("vc-old", WAV)] * 2
        assert list(box.ready_dir.iterdir()) == []


def _age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def _locked(monkeypatch, target: Path, name: str) -> None:
    real = getattr(Path, name)

    def locked(path, *args, **kwargs):
        if path == target:
            raise PermissionError(13, "занят")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, name, locked)
