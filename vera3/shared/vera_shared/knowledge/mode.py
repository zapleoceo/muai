"""Выключатель очереди знаний `KNOWLEDGE_QUEUE`: off (по умолчанию) или shadow. Незнакомое значение — off."""
from __future__ import annotations

from enum import StrEnum

from vera_shared import flags


class QueueMode(StrEnum):
    OFF = "off"
    SHADOW = "shadow"


def queue_mode() -> QueueMode:
    return QueueMode(flags.mode("KNOWLEDGE_QUEUE"))
