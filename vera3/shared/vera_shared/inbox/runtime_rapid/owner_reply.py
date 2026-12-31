"""An actual owner reply is context for an agent, never proof of completion."""
from __future__ import annotations

import re

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.inbox import owner_reply_repo
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.runtime_rapid import case_links, context
from vera_shared.ingest.envelope import parse_content
from vera_shared.projects.rules import is_owner

_SCOPE = ("telegram_slot", "thread_id", "message_thread_id")


def confirms(incoming: Row, reply: Row) -> bool:
    a, b = incoming.get("meta") or {}, reply.get("meta") or {}
    message, parent = a.get("msg_id"), b.get("reply_to_msg_id")
    return bool(
        incoming.get("source") == reply.get("source") == "telegram"
        and incoming.get("account") and incoming.get("account") == reply.get("account")
        and a.get("chat_kind") == b.get("chat_kind") == "private"
        and not is_owner(a.get("sender_id")) and a.get("sender_id") is not None
        and is_owner(b.get("sender_id")) and b.get("direction") in ("sent", "outgoing")
        and context.thread(incoming) == context.thread(reply)
        and all(a.get(key) == b.get(key) for key in _SCOPE)
        and message is not None and parent is not None and str(message) == str(parent)
        and not (case_links._topics(incoming) and case_links._topics(reply)
                 and case_links._topics(incoming) != case_links._topics(reply))
        and re.sub(r"\[[^\]]*\]", "", parse_content(reply.get("content") or "").body).strip()
    )


async def find(db: AsyncSession, row: Row) -> int | None:
    if row.get("source") != "telegram" or not row.get("account"):
        return None
    incoming = await db.get(EventRow, row["id"])
    if incoming is None:
        return None
    for event in await owner_reply_repo.candidates(db, incoming):
        reply = {"id": event.id, "source": event.source, "account": event.account,
                 "meta": event.metadata_, "triage": event.triage_metadata,
                 "content": event.content_text}
        if confirms(row, reply):
            return event.id
    return None
