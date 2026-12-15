"""Клип поручения: WAV по контракту, объявление сходится с байтами, осечка — без аудио."""
from __future__ import annotations

import hashlib
import io
import logging
import wave

import pytest

from vera_listener import config as config_mod
from vera_listener.command_audio import encode_wav, mic_ring_for, with_audio
from vera_listener.config import Config
from vera_listener.mic_ring import FRAME_BYTES, MicRing

FRAME_S = 0.032
ZERO = 1000.0
COMMAND = {"command_id": "vc-1", "kind": "command", "start": 10.0, "end": 14.0}


def _ring(seconds: float = 30.0) -> MicRing:
    ring = MicRing()
    for i in range(int(seconds / FRAME_S)):
        ring.push(ZERO + i * FRAME_S, b"\x01\x00" * (FRAME_BYTES // 2))
    return ring


def test_wav_is_pcm16_16khz_mono():
    pcm = b"\x01\x00" * 16_000
    with wave.open(io.BytesIO(encode_wav(pcm)), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 16_000)
        assert wav.readframes(wav.getnframes()) == pcm


def test_command_declares_the_clip_it_carries():
    command, wav = with_audio(COMMAND, _ring(), ZERO)
    assert wav is not None and wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    audio = command["audio"]
    assert audio["format"] == "wav"
    assert audio["bytes"] == len(wav)
    assert audio["sha256"] == hashlib.sha256(wav).hexdigest()
    assert (audio["lead_ms"], audio["tail_ms"]) == (1500, 1500)
    assert audio["duration_ms"] == pytest.approx(7000, abs=70)
    assert {k: v for k, v in command.items() if k != "audio"} == COMMAND


def test_clip_covers_session_time_shifted_by_session_zero():
    ring = MicRing()
    for i in range(int(30.0 / FRAME_S)):
        marker = 1 if 10.0 <= i * FRAME_S < 14.0 else 0
        ring.push(ZERO + i * FRAME_S, bytes([marker, 0]) * (FRAME_BYTES // 2))
    _, wav = with_audio(COMMAND, ring, ZERO)
    with wave.open(io.BytesIO(wav), "rb") as clip:
        pcm = clip.readframes(clip.getnframes())
    loud = [i for i in range(0, len(pcm), 2) if pcm[i]]
    assert loud[0] / 32_000 == pytest.approx(1.5, abs=2 * FRAME_S)
    assert (len(pcm) - loud[-1]) / 32_000 == pytest.approx(1.5, abs=2 * FRAME_S)


def test_empty_ring_sends_the_command_as_before(caplog):
    with caplog.at_level("WARNING", logger="listener.command_audio"):
        command, wav = with_audio(COMMAND, MicRing(), ZERO)
    assert wav is None and command == COMMAND
    assert "без аудио" in caplog.text


def test_cutting_failure_sends_the_command_as_before(caplog):
    class Broken(MicRing):
        def cut(self, *_a, **_k):
            raise RuntimeError("boom")

    with caplog.at_level("WARNING", logger="listener.command_audio"):
        command, wav = with_audio(COMMAND, Broken(), ZERO)
    assert wav is None and "audio" not in command
    assert "RuntimeError" in caplog.text


def test_no_audio_token_means_no_ring_and_one_info(caplog):
    with caplog.at_level(logging.INFO, logger="listener.command_audio"):
        assert mic_ring_for(Config(audio_token="")) is None
    [record] = [r for r in caplog.records if "VERA_LISTENER_AUDIO_TOKEN" in r.getMessage()]
    assert record.levelno == logging.INFO


def test_audio_token_turns_the_ring_on():
    assert isinstance(mic_ring_for(Config(audio_token="t")), MicRing)


def test_commands_off_means_no_ring_even_with_token():
    assert mic_ring_for(Config(audio_token="t", voice_commands=False)) is None


def test_reprompt_never_carries_recording():
    prompt = {**COMMAND, "kind": "reprompt"}
    assert with_audio(prompt, _ring(), ZERO) == (prompt, None)


def test_token_comes_from_listener_env(tmp_path, monkeypatch):
    env = tmp_path / "listener.env"
    env.write_text("INTERNAL_SECRET=s\nVERA_LISTENER_AUDIO_TOKEN= tok \n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "ENV_FILE", env)
    monkeypatch.setattr(config_mod, "LEGACY_ENV_FILE", tmp_path / "none.env")
    monkeypatch.delenv("VERA_LISTENER_AUDIO_TOKEN", raising=False)
    assert config_mod.load_config().audio_token == "tok"
