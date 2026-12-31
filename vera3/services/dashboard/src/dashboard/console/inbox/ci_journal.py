"""Project only checked CI facts and allowlisted callback results onto existing GET feeds."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow as Audit
from vera_shared.db.models_office_mail import OfficeMailItemRow as Signal
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.ingest.gmail_mark_read import AUDIT_KIND
from vera_shared.office.mail_intake import ci_decision, ci_mark_proof, ci_rules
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
    result = Audit.args["result"].as_string()
    tries = Audit.args["tries"].as_integer()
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
        callbacks: dict[int, list[dict]] = {}
        for event_id, code, count in await db.execute(
            select(Audit.target_id, result, tries).where(
                Audit.target_kind == AUDIT_KIND, Audit.target_id.in_(receipts),
            ).order_by(Audit.id)
        ):
            status = code if isinstance(code, str) and _RESULT.fullmatch(code) else "not_confirmed"
            callbacks.setdefault(event_id, []).append({"result": status, "tries": count or 1})
    return {event_id: entry(items[key], callbacks.get(event_id), acceptance)
            for event_id, key in receipts.items() if key in items}
