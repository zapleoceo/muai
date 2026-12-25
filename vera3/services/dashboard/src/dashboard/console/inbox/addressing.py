"""Whom a message of a Telegram group names by @username: the owner, or somebody else."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, or_, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_graph import EntityRow
from vera_shared.links.context_data import owner_entity_id
from vera_shared.links.matcher_text import USERNAME
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import mark_read_gate
from dashboard.console.inbox.policy import Row
from dashboard.console.inbox.routing_gate import is_request
from dashboard.event_text import parse_content

OWNER, OTHER = "owner", "other"
OWN_WINDOW = timedelta(days=30)
ASKS = ("needs_owner", "reply_needed")
ASKED = "В группе обращаются к владельцу по нику. Нужен ли ответ?"


async def _owner_names(named: set[str]) -> set[str]:
    """Usernames of the owner known to the source: his own record, and the senders of his own messages."""
    ident, meta, names = await owner_entity_id(), Event.metadata_, set()
    sender = func.lower(meta["sender_username"].as_string())
    async with get_session() as db:
        entity = await db.get(EntityRow, ident) if ident else None
        name = (entity.attributes or {}).get("username") if entity else None
        if isinstance(name, str):
            names.add(name.lstrip("@").casefold())
        if not names & named:  # another account of the owner has a name of its own
            names.update(await db.scalars(select(sender).where(
                Event.source == "telegram", Event.occurred_at >= utc_naive_now() - OWN_WINDOW, sender.in_(named),
                or_(meta["direction"].as_string() == "sent", meta["author_role"].as_string() == "self")).limit(1)))
    return names - {""}


async def addressee(row: Row) -> str | None:
    """None when nobody is named, or when the name of the owner is not known."""
    meta = row.get("meta") or {}
    if row.get("source") != "telegram" or meta.get("chat_kind") != "group" or meta.get("direction") != "received":
        return None
    named = {name.casefold() for name in USERNAME.findall(parse_content(row.get("content")).body)}
    if not named or not (owner := await _owner_names(named)):
        return None
    if owner & named:
        return OWNER
    # A reply may continue a talk with the owner.
    return None if meta.get("reply_to_msg_id") else OTHER


async def apply(result: Row, row: Row) -> Row:
    """A question to another member is not the owner's, a question to the owner is not closed silently.

    What the models were not sure of, and money, dates or threats, stay as they were decided."""
    audit = result.get("_dispatcher") or {}
    reaction = audit.get("reaction")
    if row.get("owner_answer") or result.get("route") not in ("memory", "reply"):
        return result
    kept = {key: value for key, value in result.items() if key != "low_confidence"}
    if (reaction in ASKS and not str(audit.get("by")).startswith("rule:") and not mark_read_gate.sensitive(row)
            and await addressee(row) == OTHER):
        return {**kept, "route": "memory", "own": False, "linked": None, "review": False, "question": None,
                "outcome": "обращаются к другому участнику группы", "_dispatcher": {**audit, "reaction": "no_action"}}
    if reaction == "no_action" and is_request(row) and await addressee(row) == OWNER:
        return {**kept, "review": True, "question": ASKED, "_dispatcher": {**audit, "reaction": "needs_owner"}}
    return result
