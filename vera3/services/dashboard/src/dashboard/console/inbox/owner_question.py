"""An open question always has somebody to answer it: the owner in Telegram, or DOT and Claude Duet by its number."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.clarification import KIND, UNASKED
from vera_shared.inbox.read_policy import Row
from vera_shared.voice_help.send_policy import stamp

STAGE = "question_unasked"
# Telegram did not confirm the message, and the bot has already checked the chat and repeated it.
UNSURE = "question_unsure"
LOST = ("sending", "unknown")
SENDING = timedelta(minutes=15)


def _lost(body: Row, now: datetime) -> bool:
    """The bot itself settles an unclear message: it checks the chat and repeats once. Only what it left is lost."""
    since = max(stamp(body.get(key)) or datetime.min for key in ("at", "claimed_at", "repeat_at"))
    return body.get("delivery") in LOST and now - since >= SENDING


def _stage(body: Row, leader: Row | None, now: datetime) -> str | None:
    """Why nobody will answer this open question. `leader` is the one that was sent for the whole dialog."""
    if body.get(UNASKED):
        return STAGE
    if now - datetime.fromisoformat(body["at"]) < SENDING:
        return None
    if body.get("delivery") in LOST:
        return UNSURE if _lost(body, now) else None
    if not body.get("grouped_with"):
        return None
    if leader is None or leader.get("status") != "open" or leader.get(UNASKED):
        return STAGE
    return UNSURE if _lost(leader, now) else None


async def find_unasked(now: datetime, scan: timedelta) -> list[Row]:
    """Open questions that the owner will not see. Each number goes to `stuck_signal` once."""
    async with get_session() as db:
        rows = (await db.execute(
            select(Item.id, Item.body).where(
                Item.kind == KIND, Item.body["status"].as_string() == "open",
                Item.body["at"].as_string() >= (now - scan).isoformat()))).all()
        leaders = dict((await db.execute(select(Item.id, Item.body).where(
            Item.kind == KIND,
            Item.id.in_({body["grouped_with"] for _, body in rows if body.get("grouped_with")})))).all())
        stages = {key: stage for key, body in rows
                  if (stage := _stage(body, leaders.get(body.get("grouped_with")), now))}
        # By number: a join on the text key would read all events.
        shown = {str(ident) for ident in await db.scalars(select(Event.id).where(
            Event.id.in_([int(key) for key in stages]), Event.triage_status != "hidden"))}
        taken = {key for key, body in await db.execute(select(Item.id, Item.body).where(
            Item.kind == repo.RECEIPT, Item.id.in_(list(stages)))) if (body or {}).get("task_id")}
    return [{"id": key, "mark": f"{KIND}:{key}", "stage": stages[key], "name": f"№{key}",
             "age_s": int((now - datetime.fromisoformat(body["at"])).total_seconds())}
            for key, body in rows if key in stages and key in shown - taken]
