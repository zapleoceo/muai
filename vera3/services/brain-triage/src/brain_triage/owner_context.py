"""The owner's private triage context: family, job and contacts live in the database, the public code keeps generic text.

A missing, broken or unreadable record never stops triage: it continues with the generic text, and DOT and Duet get a message.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.office.executors.broker_alerts import post_alert
from vera_shared.office.monitor_notice import SENDER
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

KEY = ("triage_owner", "context")
RECIPIENTS = ("dot", "claude-duet")
_REASON = {"missing": "нет", "broken": "испорчена", "unreadable": "не прочиталась из-за ошибки базы"}
# Alerts this process has already delivered, so a busy queue does not query the room on every call.
_told: set[str] = set()
# Alerts not delivered yet: message key -> text.
_due: dict[str, str] = {}


@dataclass(frozen=True)
class OwnerContext:
    context: str
    family: str


def _parse(body: object) -> OwnerContext:
    if not isinstance(body, dict):
        raise ValueError("triage owner context must be an object")
    context, family = body.get("context"), body.get("family")
    if not (isinstance(context, str) and context.strip() and isinstance(family, str) and family.strip()):
        raise ValueError("triage owner context needs non-empty 'context' and 'family'")
    return OwnerContext(context=context, family=family)


async def load_owner_context() -> OwnerContext | None:
    """Read on every call, so an edit works without a release. None: use the generic text."""
    owner, problem = await _read()
    if problem:
        _note(problem)
    await _deliver()
    return owner


async def _read() -> tuple[OwnerContext | None, str]:
    try:
        async with get_session() as s:
            row = await s.get(ConsoleStudioItemRow, KEY)
    except Exception as exc:   # whatever failed, an event must not lose an attempt over optional text
        log.warning("triage owner context not read: %s", type(exc).__name__)
        return None, "unreadable"
    if row is None:
        return None, "missing"
    try:
        return _parse(row.body), ""
    except ValueError:
        return None, "broken"


def _note(problem: str) -> None:
    key = f"triage-owner-context:{problem}:{utc_naive_now():%Y-%m-%d}"
    if key in _told or key in _due:
        return
    log.warning("triage owner context is %s, using the generic prompt", problem)
    _due[key] = (f"Разбор входящих идёт по общему тексту, без личного контекста владельца: запись "
                 f"{'/'.join(KEY)} в console_studio_items {_REASON[problem]}. Оценка срочного может быть хуже. "
                 "Как восстановить: vera3/docs/brain.md, «Личный контекст разбора в базе».")


async def _deliver() -> None:
    """One message a day per problem and recipient. While the database is down it waits for a later call."""
    for key, body in list(_due.items()):
        for to in RECIPIENTS:
            if not await post_alert(f"{key}:{to}", SENDER, body, recipient=to):
                return
        _due.pop(key, None)
        _told.add(key)
