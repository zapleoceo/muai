"""Synthetic capture only. The fake native stream exposes both ends of a long hold."""
from __future__ import annotations

import io
import json
import wave
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_ptt import MIC_PCM, OTHER, Rig

from vera_listener.capture import MIC, SYSTEM, Frame
from vera_listener.config import Config
from vera_listener.ptt import deliver
from vera_listener.tinyasr import TinyASR
from vera_listener.transcriber import Transcriber
from vera_listener.vad import FRAME_S


def _delayed_release() -> Rig:
    rig = Rig()
    rig.frames(False, 220)
    for i in range(21):
        rig.t += FRAME_S
        rig.keys.ptt_down.return_value = i < 20
        rig.button.consume(Frame(MIC, rig.t, MIC_PCM), True, rig.t)
    assert rig.jobs.empty()
    assert not rig.status.ptt.is_set()
    return rig


@pytest.mark.parametrize("echo", [True, False])
def test_late_loopback_must_cover_the_whole_hold(echo: bool) -> None:
    rig = _delayed_release()
    for i in range(20, 0, -1):
        assert rig.jobs.empty()
        rig.button.consume(Frame(SYSTEM, rig.t - i * FRAME_S, OTHER), echo and i == 1, rig.t)
    transcriber, outbox = Mock(), Mock()
    transcriber.transcribe.return_value = [SimpleNamespace(text="Моё поручение")]
    deliver(rig.jobs.get_nowait()[1], transcriber, outbox)
    assert outbox.put.call_count == int(not echo)
    assert rig.jobs.empty()


def test_missing_loopback_times_out_without_sending() -> None:
    rig = _delayed_release()
    for _ in range(40):
        rig.t += FRAME_S
        rig.button.consume(Frame(MIC, rig.t, MIC_PCM), False, rig.t)
    rig.frames(False, 10)
    assert not rig.button.waiting
    assert rig.jobs.empty()


def test_mic_dropout_with_continuing_loopback_cancels_until_release() -> None:
    rig = Rig()
    rig.frames(False, 220)
    rig.frames(True, 20)
    assert rig.status.ptt.is_set()
    for _ in range(10):
        rig.t += FRAME_S
        rig.button.consume(Frame(SYSTEM, rig.t, OTHER), False, rig.t)
    assert not rig.status.ptt.is_set()
    assert rig.button.current is None
    rig.frames(True, 20)
    rig.frames(False, 2)
    assert rig.jobs.empty()


@pytest.mark.parametrize("when", ["queued", "in_asr", "pause_resume_in_asr"])
def test_pause_invalidates_pending_delivery(when: str) -> None:
    rig = Rig()
    rig.frames(False, 220)
    rig.frames(True, 20)
    rig.frames(False, 1)
    transcriber, outbox = Mock(), Mock()

    def asr(pcm: bytes, track: str) -> list[SimpleNamespace]:
        rig.status.pause.set(None)
        if when == "pause_resume_in_asr":
            rig.status.pause.clear()
        return [SimpleNamespace(text="Сохранить заметку")]

    if when == "queued":
        rig.status.pause.set(None)
        rig.status.pause.clear()
    transcriber.transcribe.side_effect = asr
    deliver(rig.jobs.get_nowait()[1], transcriber, outbox)
    assert transcriber.transcribe.call_count == int(when != "queued")
    outbox.put.assert_not_called()


@pytest.mark.parametrize("tail", ["финиш", "текст,"])
def test_limit_queues_once_with_full_tinyasr_stream_and_wav(tail: str) -> None:
    rig = Rig()
    rig.frames(False, 220)
    rig.frames(True, 10, voiced=False)
    rig.frames(True, 6239)
    assert rig.status.ptt.is_set() and rig.jobs.empty()
    rig.frames(True, 1)
    assert not rig.status.ptt.is_set()
    job, rec = rig.jobs.get_nowait()
    assert job == "ptt"
    rig.frames(True, 50)
    assert not rig.status.ptt.is_set()
    rig.frames(False, 2)
    assert rig.jobs.empty()
    rig.frames(True, 11)
    rig.frames(False, 1)
    assert rig.jobs.qsize() == 1

    engine = object.__new__(TinyASR)
    engine.model, engine.lib = 1, Mock()
    head = ("слово " * 1999).rstrip()
    engine.lib.tinyasr_file_next.side_effect = [
        json.dumps([{"start": 0, "end": 190, "text": head}]).encode(), None,
        json.dumps([{"start": 199, "end": 200, "text": tail}]).encode(), None,
    ]
    transcriber = Transcriber(Config(stt_backend="tinyasr", language="ru"))
    transcriber._pipe = engine
    outbox = Mock()
    deliver(rec, transcriber, outbox)
    engine.lib.tinyasr_file_push.assert_called_once()
    assert engine.lib.tinyasr_file_push.call_args.args[-1] == 3_200_000
    engine.lib.tinyasr_file_finish.assert_called_once()
    outbox.put.assert_called_once()
    command, wav = outbox.put.call_args.args
    assert command["kind"] == "command"
    assert command["instruction"] == f"{head} {tail}"
    assert command["fragment"] == [{"start": 0, "end": 200, "text": f"{head} {tail}"}]
    assert command["audio"]["duration_ms"] == 200_000
    assert len(wav) == command["audio"]["bytes"] == 6_400_044
    with wave.open(io.BytesIO(wav)) as reader:
        assert reader.readframes(reader.getnframes()) == MIC_PCM * 6250
