"""Звук голосового поручения: клип из кольца микрофона и его объявление.

Исполнитель задачи перепроверяет по звуку, что именно попросил владелец, —
распознавание ошибается в именах и цифрах. Клип — [начало реплики с кодовой
фразой − 1.5 с, конец просьбы + 1.5 с] в часах сессии (`start`/`end`
поручения), переведённых в часы захвата прибавлением нуля сессии.

Клип — надстройка: любая осечка здесь оставляет поручение ровно таким, каким
оно было без звука, с предупреждением в логе.
"""
from __future__ import annotations

import hashlib
import io
import logging
import wave
from typing import Any

from vera_listener.config import Config
from vera_listener.hold import BYTES_PER_S
from vera_listener.mic_ring import Clip, MicRing

log = logging.getLogger("listener.command_audio")

LEAD_S = 1.5
TAIL_S = 1.5
SAMPLE_RATE = BYTES_PER_S // 2


def mic_ring_for(config: Config) -> MicRing | None:
    """Без токена слушателя сервер клип не примет — незачем его резать и объявлять."""
    if not config.voice_commands:
        return None
    if not config.audio_token:
        log.info("VERA_LISTENER_TOKEN (или VERA_LISTENER_AUDIO_TOKEN) не задан — "
                 "поручения уходят без клипа")
        return None
    return MicRing()


def encode_wav(pcm: bytes) -> bytes:
    """PCM16 16 кГц моно → WAV."""
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return out.getvalue()


def declare(wav: bytes, clip: Clip) -> dict[str, Any]:
    return {
        "format": "wav",
        "bytes": len(wav),
        "duration_ms": round(len(clip.pcm) / BYTES_PER_S * 1000),
        "sha256": hashlib.sha256(wav).hexdigest(),
        "lead_ms": round(clip.lead_s * 1000),
        "tail_ms": round(clip.tail_s * 1000),
    }


def with_audio(command: dict[str, Any], ring: MicRing,
               session_zero: float) -> tuple[dict[str, Any], bytes | None]:
    """→ (поручение, WAV). Без клипа — исходное поручение и None."""
    if command.get("kind") != "command":
        return command, None
    try:
        clip = ring.cut(session_zero + float(command["start"]),
                        session_zero + float(command["end"]),
                        lead_s=LEAD_S, tail_s=TAIL_S)
        if clip is None:
            log.warning("поручение %s: в кольце микрофона нет звука просьбы — "
                        "уходит без аудио", command["command_id"])
            return command, None
        wav = encode_wav(clip.pcm)
        return {**command, "audio": declare(wav, clip)}, wav
    except Exception as e:                                  # noqa: BLE001
        # Поручение ценнее клипа: сбой нарезки не имеет права его задержать.
        log.warning("поручение %s: клип не собрался (%s) — уходит без аудио",
                    command.get("command_id"), type(e).__name__)
        return command, None
