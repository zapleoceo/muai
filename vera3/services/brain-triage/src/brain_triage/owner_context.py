"""The owner's private triage context: names and addresses live in the database, the public code keeps generic text.

A missing or broken record never stops triage: it continues with the generic text, and DOT and Duet get a message.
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
_REASON = {"missing": "нет", "broken": "испорчена"}
# Alerts this process has already delivered, so a busy queue does not query the room on every call.
_told: set[str] = set()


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
    async with get_session() as s:
        row = await s.get(ConsoleStudioItemRow, KEY)
    if row is None:
        await _alert("missing")
        return None
    try:
        return _parse(row.body)
    except ValueError:
        await _alert("broken")
        return None


async def _alert(state: str) -> None:
    """One message a day per recipient, whatever the number of replicas and events."""
    key = f"triage-owner-context:{state}:{utc_naive_now():%Y-%m-%d}"
    if key in _told:
        return
    log.warning("triage owner context is %s, using the generic prompt", state)
    body = (f"Разбор входящих идёт по общему тексту, без личного контекста владельца: запись "
            f"{'/'.join(KEY)} в console_studio_items {_REASON[state]}. Оценка срочного может быть хуже. "
            "Как восстановить: vera3/docs/brain.md, «Личный контекст разбора в базе».")
    posted = [await post_alert(f"{key}:{to}", SENDER, body, recipient=to) for to in RECIPIENTS]
    if all(posted):
        _told.add(key)
