"""Close "a reply is needed" once the owner has written in the same dialog after the message."""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import and_, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.events.dialog import same_dialog
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.timeutil import utc_naive_now

from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
PAGE = 16
WINDOW = timedelta(days=14)
REASON = "Вы уже ответили в этой переписке"


def _waiting(receipt: dict) -> bool:
    return (receipt.get("dispatcher_reaction") == "reply_needed" and receipt.get("decision") == "memory"
            and not receipt.get("task_id") and not receipt.get("review"))


async def _replied(event: Event) -> bool:
    match = same_dialog(event)
    if match is None:
        return False
    meta = Event.metadata_
    own = or_(meta["direction"].as_string().in_(("sent", "outgoing")), meta["author_role"].as_string() == "self",
              meta["from_me"].as_boolean().is_(True))
    if (event.metadata_ or {}).get("is_group"):
        # Any message in a group is not an answer. Only a direct reply is.
        number = (event.metadata_ or {}).get("msg_id")
        if type(number) is not int:
            return False
        own = and_(own, meta["reply_to_msg_id"].as_integer() == number)
    async with get_session() as db:
        return await db.scalar(select(Event.id).where(
            match, own, Event.occurred_at > event.occurred_at).limit(1)) is not None


async def settle_answered(after: str = "") -> str:
    """One page of waiting replies. Returns the cursor of the next page, empty after the last one.

    Only the receipt changes. The text of the owner's message is never read."""
    now = utc_naive_now()
    body = Item.body
    async with get_session() as db:
        keys = list(await db.scalars(select(Item.id).where(
            Item.kind == repo.RECEIPT, Item.id > after,
            body["dispatcher_reaction"].as_string() == "reply_needed",
            body["decision"].as_string() == "memory", body["task_id"].as_string().is_(None),
            body["at"].as_string() >= jobs.stamp(now - WINDOW)).order_by(Item.id).limit(PAGE)))
    for key in keys:
        async with get_session() as db:
            event = await db.get(Event, int(key)) if key.isdigit() else None
        if event is None or not await _replied(event):
            continue
        async with st.atomic():
            receipt = await st.find(repo.RECEIPT, key) or {}
            if _waiting(receipt):
                await st.put(repo.RECEIPT, key, {**receipt, "dispatcher_reaction": "no_action",
                                                 "reason": REASON, "outcome_at": st.clock()})
                log.info("Closed an inbox reply that the owner has already sent")
    return keys[-1] if len(keys) == PAGE else ""
