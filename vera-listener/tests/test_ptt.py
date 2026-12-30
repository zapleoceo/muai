"""Real Acer tap/hold sequence, failure paths and the outgoing clip."""
from __future__ import annotations

import hashlib
import io
import queue
import wave
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from vera_listener.capture import MIC, SYSTEM, Frame
from vera_listener.ptt import PushToTalk, create, deliver
from vera_listener.status import IDLE, PTT, Status
from vera_listener.vad import FRAME_S

MIC_PCM = b"\x02\x00" * 512
OTHER = b"\x77\x00" * 512


class Rig:
    def __init__(self):
        self.keys = Mock()
        self.keys.ptt_focus.return_value = 42
        self.keys.ptt_cancel.return_value = False
        self.keys.available.return_value = True
        self.jobs = queue.Queue()
        self.status = Status()
        self.button = PushToTalk(self.keys, self.status, self.jobs)
        self.t = 10.0

    def frames(self, down, n, *, voiced=True, system=False):
        self.keys.ptt_down.return_value = down
        for _ in range(n):
            self.t += FRAME_S
            assert not self.button.consume(Frame(SYSTEM, self.t, OTHER), system, self.t)
            self.button.consume(Frame(MIC, self.t, MIC_PCM), voiced, self.t)


def test_one_hold_one_command_and_only_mic_wav():
    rig = Rig()
    rig.frames(False, 220)
    rig.frames(True, 1)
    rig.frames(False, 15)
    assert rig.jobs.empty()
    rig.frames(True, 37)
    assert rig.status.snapshot()["state"] == PTT
    rig.frames(False, 5)
    assert rig.status.snapshot()["state"] == IDLE
    kind, rec = rig.jobs.get_nowait()
    assert kind == "ptt" and rig.jobs.empty()
    transcriber, outbox = Mock(), Mock()
    transcriber.transcribe.return_value = [SimpleNamespace(text="Проверка кнопки.")]
    deliver(rec, transcriber, outbox)
    transcriber.transcribe.assert_called_once_with(MIC_PCM * 37, track=MIC)
    outbox.put.assert_called_once()
    command, wav = outbox.put.call_args.args
    assert command["instruction"] == "Проверка кнопки"
    assert command["command_id"] == command["session_id"]
    assert command["audio"]["sha256"] == hashlib.sha256(wav).hexdigest()
    with wave.open(io.BytesIO(wav)) as audio:
        assert audio.getframerate() == 16000
        assert audio.readframes(audio.getnframes()) == MIC_PCM * 37


@pytest.mark.parametrize("case", ["escape", "lock", "focus", "pause", "gap", "timeout",
                                  "empty", "held_at_start"])
def test_cancel_until_release(case):
    rig = Rig()
    if case != "held_at_start":
        rig.frames(False, 220)
    rig.frames(True, 12, voiced=case != "empty")
    if case == "escape":
        rig.keys.ptt_cancel.return_value = True
    if case == "lock":
        rig.keys.available.return_value = False
    if case == "focus":
        rig.keys.ptt_focus.return_value = 99
    if case == "pause":
        rig.button.cancel()
    if case == "gap":
        rig.t += 1
    rig.frames(True, 1000 if case == "timeout" else 10, voiced=case != "empty")
    rig.frames(False, 2)
    assert rig.jobs.empty()
    assert not rig.status.ptt.is_set()


@pytest.mark.parametrize(("text", "system"), [("", False), ("...", False), ("Отправь письмо", True)])
def test_reject_silence_and_possible_echo(text, system):
    rig = Rig()
    rig.frames(False, 220)
    rig.frames(True, 16, system=system)
    rig.frames(False, 1)
    transcriber, outbox = Mock(), Mock()
    transcriber.transcribe.return_value = [SimpleNamespace(text=text)]
    deliver(rig.jobs.get_nowait()[1], transcriber, outbox)
    outbox.put.assert_not_called()


def test_opt_in_and_existing_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr("vera_listener.ptt.sys.platform", "win32")
    config = SimpleNamespace(root=tmp_path, voice_commands=True, audio_token="test")
    assert create(config, Status(), queue.Queue()) is None
    (tmp_path / "acer-ptt.enabled").touch()
    config.audio_token = ""
    assert create(config, Status(), queue.Queue()) is None
    config.audio_token, config.voice_commands = "test", False
    assert create(config, Status(), queue.Queue()) is None
