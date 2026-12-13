"""Ссылка задачи на клип голосовой просьбы: исполнитель слушает, что сказано на самом деле.

Ссылка — на страницу пульта под входом владельца, а не на сам WAV: в комнату
уходит только адрес, голос из базы без входа не отдаётся. Ссылка ставится по
объявлению клипа, даже если байты ещё в пути — страница тогда так и скажет.
"""
from __future__ import annotations

import os
from typing import Any

from vera_shared.voice_command_audio import declared_audio

#: Тот же адрес пульта, что у ссылок входа и OAuth в дашборде.
DEFAULT_DASHBOARD_BASE_URL = "https://dima.veranda.my"
VOICE_COMMAND_PAGE = "/voice/commands/"
EXCERPT_CHARS = 300


def voice_command_url(command_id: str) -> str:
    base = os.environ.get("DASHBOARD_BASE_URL", DEFAULT_DASHBOARD_BASE_URL).rstrip("/")
    return f"{base}{VOICE_COMMAND_PAGE}{command_id}"


def audio_ref(command_id: str, source: dict[str, Any] | None,
              recognized: str) -> dict[str, str] | None:
    """`recognized` — уже вычищенный (`redact_secrets`) текст поручения."""
    declared = declared_audio(source)
    if declared is None:
        return None
    seconds = max(1, round(int(declared.get("duration_ms") or 0) / 1000))
    head = f"Аудио просьбы ({seconds} с) — прослушать в пульте; распознано: "
    room = EXCERPT_CHARS - len(head)
    text = recognized if len(recognized) <= room else f"{recognized[:room - 1]}…"
    return {"kind": "url", "ref": voice_command_url(command_id), "excerpt": head + text}
