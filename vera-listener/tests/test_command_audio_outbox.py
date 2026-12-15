"""Клип поручения: лежит до первой отправки, грузится после 200, переживает перезапуск."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from vera_listener.command_outbox import CommandOutbox

WAV = b"RIFF\x00\x00\x00\x00WAVEdata"
CMD = {"command_id": "vc-1", "kind": "command", "instruction": "напиши мне",
       "audio": {"format": "wav", "bytes": len(WAV)}}


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Server:
    def __init__(self, posts=None, uploads=None):
        self.posts = list(posts or [])
        self.uploads = list(uploads or [])
        self.posted: list[dict] = []
        self.uploaded: list[tuple[str, bytes]] = []
        self.seen_wav_on_post: list[bool] = []

    def post(self, command):
        self.posted.append(command)
        return self.posts.pop(0) if self.posts else (True, True, "HTTP 200")

    def upload(self, command_id, body):
        self.uploaded.append((command_id, body))
        return self.uploads.pop(0) if self.uploads else (True, True, "HTTP 204")


def _box(tmp_path, server, clock=None) -> CommandOutbox:
    return CommandOutbox(tmp_path / "queue", server.post, upload=server.upload,
                         clock=clock or _Clock())


def test_clip_is_on_disk_before_the_command_is_sent(tmp_path):
    server = _Server()
    box = _box(tmp_path, server)
    original = server.post

    def post(command):
        server.seen_wav_on_post.append(box.audio.wav("vc-1").read_bytes() == WAV)
        return original(command)

    box.post = post
    box.put(CMD, WAV)
    box.flush()
    assert server.seen_wav_on_post == [True]


def test_accepted_command_uploads_and_deletes_the_clip(tmp_path):
    server = _Server()
    box = _box(tmp_path, server)
    box.put(CMD, WAV)
    assert box.flush() == 0
    assert server.posted[0]["audio"]["bytes"] == len(WAV)
    assert server.uploaded == [("vc-1", WAV)]
    assert list(box.ready_dir.iterdir()) == []


def test_clip_waits_until_the_command_is_accepted(tmp_path):
    clock = _Clock()
    server = _Server(posts=[(False, True, "HTTP 503")])
    box = _box(tmp_path, server, clock)
    box.put(CMD, WAV)
    box.flush()
    assert server.uploaded == [] and box.audio.wav("vc-1").exists()
    clock.now += 100
    box.flush()
    assert server.uploaded == [("vc-1", WAV)]


@pytest.mark.parametrize("code", [401, 404, 500, 503])
def test_unseen_command_or_server_error_is_retried(tmp_path, code):
    clock = _Clock()
    server = _Server(uploads=[(False, True, f"HTTP {code}: x")])
    box = _box(tmp_path, server, clock)
    box.put(CMD, WAV)
    box.flush()
    assert box.audio.wav("vc-1").exists() and box.backoff_s > 0
    box.flush()
    assert len(server.uploaded) == 1
    clock.now += 100
    box.flush()
    assert len(server.uploaded) == 2 and not box.audio.wav("vc-1").exists()


def test_network_failure_is_retried(tmp_path):
    clock = _Clock()
    server = _Server(uploads=[(False, True, "URLError: down")])
    box = _box(tmp_path, server, clock)
    box.put(CMD, WAV)
    box.flush()
    clock.now += 100
    box.flush()
    assert len(server.uploaded) == 2 and list(box.ready_dir.iterdir()) == []


@pytest.mark.parametrize("code", [400, 409, 410, 413, 422])
def test_rejected_clip_is_parked(tmp_path, code):
    server = _Server(uploads=[(False, False, f"HTTP {code}: x")])
    box = _box(tmp_path, server)
    box.put(CMD, WAV)
    box.flush()
    assert (box.failed_dir / "vc-1.wav").read_bytes() == WAV
    assert list(box.ready_dir.iterdir()) == []
    box.flush()
    assert len(server.uploaded) == 1


def test_rejected_command_takes_its_clip_to_failed(tmp_path):
    server = _Server(posts=[(False, False, "HTTP 422: x")])
    box = _box(tmp_path, server)
    box.put(CMD, WAV)
    box.flush()
    assert {p.name for p in box.failed_dir.iterdir()} == {"vc-1.json", "vc-1.wav"}
    assert server.uploaded == []


def test_parked_clips_are_pruned_with_commands(tmp_path):
    box = _box(tmp_path, _Server())
    old = box.failed_dir / "vc-old.wav"
    old.write_bytes(WAV)
    week_ago = time.time() - 8 * 24 * 3600
    os.utime(old, (week_ago, week_ago))
    assert box.prune_failed() == 1 and not old.exists()


def test_delivered_command_still_uploads_its_clip_after_restart(tmp_path):
    server = _Server(uploads=[(False, True, "URLError: down")])
    box = _box(tmp_path, server)
    box.put(CMD, WAV)
    box.flush()
    assert not (box.ready_dir / "vc-1.json").exists()
    again_server = _Server()
    again = _box(tmp_path, again_server)
    assert again.flush() == 0
    assert again_server.posted == [] and again_server.uploaded == [("vc-1", WAV)]
    assert list(again.ready_dir.iterdir()) == []


def test_restart_between_audio_marker_and_json_unlink_does_not_resend_command(tmp_path):
    server = _Server()
    box = _box(tmp_path, server)
    box.put(CMD, WAV)
    box.audio.delivered("vc-1")
    restarted = _box(tmp_path, server)
    restarted.flush()
    assert server.posted == []
    assert server.uploaded == [("vc-1", WAV)] and not list(restarted.ready_dir.iterdir())


def test_temporarily_locked_clip_keeps_marker_until_retry_after_restart(tmp_path, monkeypatch):
    server = _Server()
    box = _box(tmp_path, server)
    box.put(CMD, WAV)
    wav = box.audio.wav("vc-1")
    read = Path.read_bytes

    def locked(path):
        if path == wav:
            raise PermissionError("temporary lock")
        return read(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", locked)
        box.flush()
        assert box.backoff_s > 0 and box.audio.marker("vc-1").exists()
    _box(tmp_path, server).flush()
    assert len(server.posted) == 1 and server.uploaded == [("vc-1", WAV)]
    assert not list(box.ready_dir.iterdir())


def test_undelivered_command_and_clip_both_survive_restart(tmp_path):
    box = _box(tmp_path, _Server(posts=[(False, True, "URLError: down")]))
    box.put(CMD, WAV)
    box.flush()
    again_server = _Server()
    _box(tmp_path, again_server).flush()
    assert [c["command_id"] for c in again_server.posted] == ["vc-1"]
    assert again_server.uploaded == [("vc-1", WAV)]


def test_orphan_clip_without_command_is_dropped_on_start(tmp_path):
    box = _box(tmp_path, _Server())
    box.audio.wav("vc-lost").write_bytes(WAV)
    server = _Server()
    again = _box(tmp_path, server)
    again.flush()
    assert not again.audio.wav("vc-lost").exists() and server.uploaded == []


def test_clip_write_failure_sends_the_command_without_audio(tmp_path, monkeypatch):
    server = _Server()
    box = _box(tmp_path, server)

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("vera_listener.command_audio_outbox._write_synced", broken)
    path = box.put(CMD, WAV)
    assert "audio" not in json.loads(path.read_text(encoding="utf-8"))
    box.flush()
    assert "audio" not in server.posted[0] and server.uploaded == []


def test_command_without_clip_behaves_as_before(tmp_path):
    server = _Server()
    box = _box(tmp_path, server)
    box.put({k: v for k, v in CMD.items() if k != "audio"})
    assert box.flush() == 0 and server.uploaded == []


@pytest.mark.parametrize("state", ["json", "marker", "orphan", "failed", "marker-and-json"])
def test_old_clip_expires_on_restart_and_network_failure(tmp_path, state):
    offline = (False, True, "URLError: offline")
    server = _Server(posts=[offline], uploads=[offline])
    box = _box(tmp_path, server)
    path = box.put(CMD, WAV)
    wav = box.audio.wav("vc-1")
    if state.startswith("marker"):
        box.audio.delivered("vc-1")
    if state not in {"json", "marker-and-json"}:
        path.unlink()
    if state == "failed":
        box.audio.park("vc-1", "HTTP 410")
        wav = box.failed_dir / wav.name
    old = time.time() - 8 * 24 * 3600
    os.utime(wav, (old, old))
    again = _box(tmp_path, server)
    again.flush()
    assert not wav.exists() and not again.audio.marker("vc-1").exists()
    assert not server.uploaded
    if state == "json":
        assert json.loads(path.read_text(encoding="utf-8"))["instruction"] == CMD["instruction"]
        assert server.posted == [{k: v for k, v in CMD.items() if k != "audio"}]
        after = _Server()
        assert _box(tmp_path, after).flush() == 0
        assert after.posted == server.posted and not after.uploaded
    else:
        assert not server.posted and not path.exists()


def test_expiry_in_backoff_and_with_upload_disabled(tmp_path):
    server = _Server(uploads=[(False, True, "URLError: down")])
    box = _box(tmp_path, server)
    box.put(CMD, WAV)
    box.flush()
    assert box.backoff_s and len(server.uploaded) == 1
    wav = box.audio.wav("vc-1")
    old = time.time() - 24 * 3600
    os.utime(wav, (old, old))
    box.flush()
    assert not list(box.ready_dir.iterdir())
    assert not box.backoff_s and len(server.uploaded) == 1
    wav.write_bytes(WAV)
    box.audio.delivered("vc-1")
    os.utime(wav, (old, old))
    CommandOutbox(tmp_path / "queue", server.post).flush()
    assert not list(box.ready_dir.iterdir())


def test_locked_expired_clip_cannot_be_uploaded(tmp_path, monkeypatch):
    server = _Server()
    box = _box(tmp_path, server)
    box.put(CMD, WAV)
    wav = box.audio.wav("vc-1")
    old = time.time() - 24 * 3600
    os.utime(wav, (old, old))
    unlink = Path.unlink

    def locked(path, **kwargs):
        if path == wav:
            raise PermissionError("temporary lock")
        return unlink(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked)
        box.flush()
        assert "audio" not in server.posted[0]
        assert not server.uploaded
    box.flush()
    assert len(server.posted) == 1 and not server.uploaded
    assert not list(box.ready_dir.iterdir())


def test_parked_clip_expires_before_failed_text(tmp_path):
    box = _box(tmp_path, _Server(posts=[(False, False, "HTTP 422")]))
    box.put(CMD, WAV)
    box.flush()
    old = time.time() - 24 * 3600
    for path in box.failed_dir.iterdir():
        os.utime(path, (old, old))
    assert box.prune_failed() == 1
    assert [p.name for p in box.failed_dir.iterdir()] == ["vc-1.json"]
