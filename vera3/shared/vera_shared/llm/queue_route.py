"""Очереди маршрутов Брокера для агентов Веры: имена и откат на capability.

Включается только `AGENT_QUEUES=on`; без неё все вызовы идут по capability.
Агент зовёт Брокер по `queue=`; если Брокер прямо отвечает «очереди нет»
или «очереди выключены» (структурный `error.type`: queue_absent / queues_off,
stage=before_job), вызов идёт по capability, как раньше. Текст отказа смотрим
только у старого Брокера без `error.type`. Любой другой отказ откатом не считается. Отсутствие очереди запоминается на минуту.
"""
from __future__ import annotations

import os
import time

TRIAGE_QUEUE = "agent.triage"
MEDIA_VISION_QUEUE = "agent.media-vision"
SESSION_PARSER_QUEUE = "agent.session-parser"
# Системные очереди Брокера повторяют цепочки этих capability (встроены в Брокер).
SYSTEM_QUEUES = {"chat:fast": "chat-fast", "chat:smart": "chat-smart"}

# Структурный отказ Брокера до создания задачи (`error.type`, stage=before_job).
QUEUE_ABSENT_TYPES = frozenset({"queue_absent", "queues_off"})
# Запас для старого Брокера без `error.type`: только эти тексты значат «очереди нет».
QUEUE_ABSENT_PHRASES = ("unknown route queue", "route queues are switched off")
_ABSENT_TTL_S = 60.0
_absent_until: dict[str, float] = {}


def queues_enabled() -> bool:
    return os.environ.get("AGENT_QUEUES", "off").strip().lower() == "on"


def system_queue_for(capability: str) -> str | None:
    return SYSTEM_QUEUES.get(capability)


def is_queue_absent(status: int | None, message: str, refusal: str | None = None) -> bool:
    """The broker's structured refusal decides; the text match is only for an older broker
    that sends no `error.type` (refusal is None)."""
    if refusal is not None:
        return status in (404, 503) and refusal in QUEUE_ABSENT_TYPES
    return status in (404, 503) and any(p in message for p in QUEUE_ABSENT_PHRASES)


def queue_usable(queue: str) -> bool:
    return queues_enabled() and _absent_until.get(queue, 0.0) <= time.monotonic()


def mark_absent(queue: str) -> None:
    _absent_until[queue] = time.monotonic() + _ABSENT_TTL_S


def reset_absent() -> None:
    _absent_until.clear()
