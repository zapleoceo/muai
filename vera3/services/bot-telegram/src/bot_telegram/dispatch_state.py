"""Состояние доставки диспетчера в refs карточки: имена refs, сроки, получатель, пауза.

Без ввода-вывода. Процесс доставки — `dispatcher.py`, отправка — `dispatch_delivery.py`,
передача — `dispatch_handoff.py`.
"""
from __future__ import annotations

import random
import re
from typing import Any

from vera_shared.backoff import exp_backoff
from vera_shared.voice_help.policy import (
    ESCALATE_TO,
    RESULT_RECIPIENT_REF,
    VOICE_FALLBACK_REF,
    VOICE_FALLBACK_TO,
)

# Журнал всех частей диспетчера пишется под прежним именем модуля.
LOGGER_NAME = "bot_telegram.dispatcher"

DISPATCHED_PREFIX = "dispatched:"
ATTEMPTS_PREFIX = "dispatch_attempts:"
NEXT_AT_PREFIX = "dispatch_next_at:"
OWNER_OFFICE_REF = "owner_dispatch: dot"
OFFERED_PREFIX = "handoff_offered:"
OFFER_ID_PREFIX = "handoff_offer_id:"
OFFER_RETRY_PREFIX = "offer_retry:"
REPLY_SEEN_PREFIX = "voice_reply_seen:"
RECIPIENT_PREFIX = RESULT_RECIPIENT_REF.split(":")[0] + ":"
MAX_ATTEMPTS = 3
LEASE_S = 60
PASS_IDLE_S = 300  # замок прохода держит своя транзакция, пока карточки доставляются в других
RECEIPT_WAIT_S = 600  # срок первой квитанции; дальше удваивается
# Больше часа: Duet обходит комнату раз в час, DOT раз в 10 минут. Столько же ждут без резерва (10+20+40 минут).
FALLBACK_WAIT_S = 4200
JITTER = 0.2
TITLE_CHARS = 120
BLOCKED_NOTE = "получатель не подтвердил получение"
OFFER_BLOCKED_NOTE = "получатель не принял передачу задачи"
ATTEST_BLOCKED_NOTE = ("подтверждение через dot разрешает результат только владельцу; "
                       "получатель результата другой")
UNVERIFIED_OFFICE_NOTE = "маршрут Office не подтверждён сохранённым origin"
_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")


def _ref_value(refs: list[dict[str, Any]], prefix: str) -> str | None:
    for r in refs:
        ref = str(r.get("ref", ""))
        if ref.startswith(prefix):
            return ref[len(prefix):].strip()
    return None


def recipient_of(refs: list[dict[str, Any]]) -> str:
    name = (_ref_value(refs, RECIPIENT_PREFIX) or "").lower()
    return name if _NAME.match(name) else ESCALATE_TO


def _is_fallback(task: dict[str, Any]) -> bool:
    return any(r.get("ref") == VOICE_FALLBACK_REF for r in task["refs"])


def _dispatch_recipient(task: dict[str, Any]) -> str:
    return VOICE_FALLBACK_TO if _is_fallback(task) else recipient_of(task["refs"])


def _with(refs: list[dict[str, Any]], prefix: str, value: str) -> list[dict[str, Any]]:
    kept = [r for r in refs if not str(r.get("ref", "")).startswith(prefix)]
    return [*kept, {"kind": "source", "ref": f"{prefix} {value}"}]


def _without(refs: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    return [r for r in refs if not str(r.get("ref", "")).startswith(prefix)]


def backoff_s(attempt: int, wait_s: int = RECEIPT_WAIT_S) -> int:
    return int(exp_backoff(attempt, wait_s,
                           jitter=random.uniform(1 - JITTER, 1 + JITTER)))
