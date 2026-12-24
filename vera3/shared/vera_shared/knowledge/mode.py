"""Выключатель очереди знаний `KNOWLEDGE_QUEUE`: off (по умолчанию) или shadow. Незнакомое значение — off."""
from __future__ import annotations

import os
from enum import StrEnum


class QueueMode(StrEnum):
    OFF = "off"
    SHADOW = "shadow"


def queue_mode() -> QueueMode:
    raw = os.environ.get("KNOWLEDGE_QUEUE", "").strip().lower()
    return QueueMode.SHADOW if raw == QueueMode.SHADOW else QueueMode.OFF
