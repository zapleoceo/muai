"""Очереди маршрутов Брокера для агентов Веры: имена и откат на capability.

Агент зовёт Брокер по `queue=`; пока очереди там нет (404) или Брокер её
не принимает (503, ROUTE_QUEUES выключен), вызов идёт по capability, как
раньше. Отсутствие очереди запоминается на минуту, чтобы не стучаться
лишним запросом на каждый вызов.
"""
from __future__ import annotations

import os
import time

TRIAGE_QUEUE = "agent.triage"
MEDIA_VISION_QUEUE = "agent.media-vision"
SESSION_PARSER_QUEUE = "agent.session-parser"
# Сборка выжимки идёт на системной очереди chat:smart — её цепочка встроена в Брокер.
SESSION_MERGE_QUEUE = "chat-smart"

QUEUE_ABSENT_STATUSES = frozenset({404, 503})
_ABSENT_TTL_S = 60.0
_absent_until: dict[str, float] = {}


def queues_enabled() -> bool:
    return os.environ.get("AGENT_QUEUES", "on").strip().lower() != "off"


def queue_usable(queue: str) -> bool:
    return queues_enabled() and _absent_until.get(queue, 0.0) <= time.monotonic()


def mark_absent(queue: str) -> None:
    _absent_until[queue] = time.monotonic() + _ABSENT_TTL_S


def reset_absent() -> None:
    _absent_until.clear()
