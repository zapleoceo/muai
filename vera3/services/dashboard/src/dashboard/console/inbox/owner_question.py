"""An open question always has somebody to answer it: the owner in Telegram, or DOT and Claude Duet."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from hashlib import sha256

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import policy
from vera_shared.inbox.clarification import KIND, UNASKED, decision_context

from dashboard.console.inbox import repo
from dashboard.console.inbox.policy import Row
from dashboard.console.inbox.triage_mode import unified

STAGE = "question_unasked"
# The owner opens the message by the link. An unsafe summary is replaced, not sent.
GENERAL = "В переписке ждут вашего решения."


def delivery(row: Row, item: Row, text: str) -> Row:
    """Arguments of `request_clarification`. Only a model that named the question itself speaks to the owner."""
    if not unified():
        return {}
    audit = item.get("_dispatcher") or {}
    asked = (bool(item.get("question")) and audit.get("reaction") == "needs_owner"
             and str(audit.get("by") or "").startswith("queue:"))
    identity = policy.source_identity(row.get("source") or "", row.get("account") or "", row.get("meta") or {})
    # A repeated question of the same dialog is delivered once, a source without an identity stays on its own.
    group = json.dumps((identity or row["id"], text.casefold()))
    return {"required": True, "owner_decision": asked, "signal_group": sha256(group.encode()).hexdigest(),
            "owner_context": decision_context(item.get("owner_context"), text) or GENERAL}


async def find_unasked(now: datetime, scan: timedelta) -> list[Row]:
    """Questions that Telegram did not take. Each number goes to `stuck_signal` once."""
    async with get_session() as db:
        rows = (await db.execute(
            select(Item.id, Item.body).where(
                Item.kind == KIND, Item.body["status"].as_string() == "open",
                Item.body[UNASKED].as_boolean().is_(True),
                Item.body["at"].as_string() >= (now - scan).isoformat()))).all()
        # By number: a join on the text key would read all events.
        shown = {str(ident) for ident in await db.scalars(select(Event.id).where(
            Event.id.in_([int(key) for key, _ in rows]), Event.triage_status != "hidden"))}
        taken = {key for key, body in await db.execute(select(Item.id, Item.body).where(
            Item.kind == repo.RECEIPT, Item.id.in_([key for key, _ in rows]))) if (body or {}).get("task_id")}
    return [{"id": key, "mark": f"{KIND}:{key}", "stage": STAGE, "name": f"№{key}",
             "age_s": int((now - datetime.fromisoformat(body["at"])).total_seconds())}
            for key, body in rows if key in shown - taken]
