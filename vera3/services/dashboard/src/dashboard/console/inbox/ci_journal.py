"""Project only checked CI facts and allowlisted callback results onto existing GET feeds."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Receipt
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_mcp import McpAuditRow as Audit
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.ingest.gmail_mark_read import AUDIT_KIND
from vera_shared.office.mail_intake import ci_decision, ci_mark_proof, ci_rules, trust
from vera_shared.office.mail_intake.repository import ROOM
from vera_shared.timeutil import utc_naive_now

_RESULT = re.compile(
    r"marked|already_read|would_mark|not_admitted|permit_unavailable|google_unavailable|google_http_[45][0-9]{2}|"
    r"sender_unproven|outside_exact_scope|kept_for_owner|has_attachments|mark_read_off|attachments_unknown"
)
_UNAVAILABLE = re.compile(r"ci-unverified:([a-z0-9_.-]+/[a-z0-9_.-]+):([0-9]{1,19})(?::([0-9]{1,9}))?")


def entry(
    item: Signal, callbacks: list[dict] | None = None, acceptance: dict[str, str] | None = None,
) -> dict[str, Any]:
    data = item.data or {}
    parts = ci_rules.parse_key(item.key)
    unavailable = _UNAVAILABLE.fullmatch(item.key)
    proof = ci_mark_proof.valid(data, item.key, item.reason)
    green = data[ci_mark_proof.PROOF]["green"] if proof else {}
    resolution = data.get("resolution") or {}
    return {
        "repo": parts[0] if parts else unavailable[1] if unavailable else None,
        "run": parts[1] if parts else int(unavailable[2]) if unavailable else None,
        "attempt": parts[2] if parts else int(unavailable[3] or "0") or None if unavailable else None,
        "sha": (parts[3] if parts else None) or (data[ci_mark_proof.PROOF]["source"]["sha"] if proof else None),
        "decision": item.decision, "reason": ci_decision.reason_text(item.decision, item.reason),
        "tasks": item.task_ids, "proof": {
            "checked": bool(parts), "green_run": green.get("run"), "green_attempt": green.get("attempt"),
            "green_sha": green.get("sha"), "deploy_runs": resolution.get("deploys") or [],
            "closed_prs": resolution.get("closed") or [],
        },
        "delivery": "office_message_recorded" if item.reason == "dispatched" else None,
        "acceptance": {task: acceptance.get(task) for task in item.task_ids} if acceptance is not None else {},
        "callbacks": callbacks or [],
    }


async def for_receipts(receipts: Mapping[int, str]) -> dict[int, dict[str, Any]]:
    if not receipts:
        return {}
    async with get_session() as db:
        items = {row.key: row for row in await db.scalars(
            select(Signal).where(Signal.kind == "ci", Signal.key.in_(set(receipts.values()))))}
        tasks = {task for item in items.values() for task in item.task_ids}
        now = utc_naive_now()
        acceptance = {
            task: "done" if state == "done" else "held" if ci_rules.live_holder(holder, until, now) else "not_held"
            for task, state, holder, until in await db.execute(
                select(Task.task_id, Task.status, Task.lease_holder, Task.lease_until).where(
                    Task.room == ROOM, Task.task_id.in_(tasks)))}
        callbacks = await _callbacks(db, list(receipts))
    return {event_id: entry(items[key], callbacks.get(event_id), acceptance)
            for event_id, key in receipts.items() if key in items}


async def _callbacks(db: AsyncSession, events: list[int]) -> dict[int, list[dict]]:
    result = Audit.args["result"].as_string()
    tries = Audit.args["tries"].as_integer()
    callbacks: dict[int, list[dict]] = {}
    for event_id, code, count in await db.execute(
        select(Audit.target_id, result, tries).where(
            Audit.target_kind == AUDIT_KIND, Audit.target_id.in_(events),
        ).order_by(Audit.id)
    ):
        status = code if isinstance(code, str) and _RESULT.fullmatch(code) else "not_confirmed"
        callbacks.setdefault(event_id, []).append({"result": status, "tries": count or 1})
    return callbacks


def _allowed_key(key: Any, repository: str) -> str | None:
    if not isinstance(key, str) or len(key) > 200:
        return None
    parts = ci_rules.parse_key(key)
    unavailable = _UNAVAILABLE.fullmatch(key)
    repo = parts[0] if parts else unavailable[1] if unavailable else None
    return key if repo == repository and repo in trust.office_repos() else None


async def for_event(event_id: int, repository: str, expected_key: str | None = None) -> dict[str, Any]:
    """Read the exact receipt and callback without mail, even outside the recent feed."""
    if expected_key is not None:
        parts = ci_rules.parse_key(expected_key) if len(expected_key) <= 200 else None
        if not parts or not parts[3] or not _allowed_key(expected_key, repository):
            raise ValueError("Нужен точный ключ CI разрешённого репозитория с SHA")
    async with get_session() as db:
        receipt = await db.scalar(select(Receipt.body).where(
            Receipt.kind == "inbox_receipt", Receipt.id == str(event_id)))
        body = receipt if isinstance(receipt, dict) else {}
        bound = _allowed_key(body.get("ci_key"), repository)
        mirror = (await db.execute(select(Inbox.id, Inbox.kv_receipt).where(
            Inbox.source_kind == "event", Inbox.source_ref == str(event_id)))).first()
        displayed = mirror.kv_receipt if mirror and isinstance(mirror.kv_receipt, dict) else {}
        display_key = _allowed_key(displayed.get("ci_key"), repository)
        # An expected key is a lookup, not evidence that this old mail was bound.
        legacy = expected_key.rsplit(":", 1)[0] if expected_key else None
        keys = list(dict.fromkeys(k for k in (bound, display_key, expected_key, legacy) if k))
        items = {row.key: row for row in await db.scalars(
            select(Signal).where(Signal.kind == "ci", Signal.key.in_(keys)))} if keys else {}
        callbacks = (await _callbacks(db, [event_id])).get(event_id, [])
    decision = body.get("decision")
    ci_reason = body.get("ci_reason")
    ci_outcome = body.get("ci_decision")
    tasks = body.get("task_ids")
    return {
        "event_id": event_id, "receipt_exists": receipt is not None,
        "inbox_item_id": mirror.id if mirror else None, "display_ci_key": display_key,
        "receipt": {
            "ci_key": bound,
            "decision": decision if decision in ("action", "memory", "pending", "noise", "work") else None,
            "ci_reason": ci_reason if isinstance(ci_reason, str) and ci_reason in ci_decision.REASONS else None,
            "ci_decision": ci_outcome if ci_outcome in ("ignored", "notified", "card_opened",
                       "would_notify", "would_open_card", "duplicate") else None,
            "tasks": [task for task in tasks if isinstance(task, str)] if bound and isinstance(tasks, list) else [],
        },
        "journal": [{
            "key": key, "bound_to_event": key == bound, "displayed_for_event": key == display_key,
            "found": key in items,
            "proof_valid": ci_mark_proof.valid(items[key].data, key, items[key].reason) if key in items else False,
            "entry": entry(items[key]) if key in items else None,
        } for key in keys],
        "callbacks": callbacks,
    }
