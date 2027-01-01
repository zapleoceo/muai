"""An actual owner reply is context for an agent, never proof of completion."""
from __future__ import annotations

import re
from email.utils import getaddresses, parseaddr

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.inbox import owner_reply_repo
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.runtime_rapid import case_links, context
from vera_shared.ingest.envelope import parse_content
from vera_shared.projects.rules import is_owner

_SCOPE = ("telegram_slot", "thread_id", "message_thread_id")
_GMAIL_CHAIN = 12


def _spoken(incoming: Row, reply: Row) -> bool:
    """The owner's own words to the same person, in the same dialog, on no other known topic."""
    a, b = incoming.get("meta") or {}, reply.get("meta") or {}
    if (not incoming.get("account") or incoming["account"] != reply.get("account")
            or incoming.get("source") != reply.get("source")
            or context.thread(incoming) != context.thread(reply)):
        return False
    if incoming["source"] == "telegram":
        own = (a.get("chat_kind") == b.get("chat_kind") == "private"
               and not is_owner(a.get("sender_id")) and a.get("sender_id") is not None
               and is_owner(b.get("sender_id")) and b.get("direction") in ("sent", "outgoing")
               and all(a.get(key) == b.get(key) for key in _SCOPE))
    else:
        own = (incoming["source"] == "gmail" and a.get("direction") == "received"
               and b.get("direction") == "sent" and b.get("author_role") == "self"
               # A forward stays in the thread too: only a letter back to its author is an answer.
               and parseaddr(a.get("from") or "")[1].casefold()
               in {address.casefold() for _, address in getaddresses([b.get("to") or ""]) if address})
    topics, other = case_links._topics(incoming), case_links._topics(reply)
    # Gmail's exact direct parent and recipient establish an answer, not a topic label.
    return bool(own and (incoming["source"] == "gmail" or not (topics and other and topics != other))
                and re.sub(r"\[[^\]]*\]", "", parse_content(reply.get("content") or "").body).strip())


def confirms(incoming: Row, reply: Row) -> bool:
    """The reply names this very message as its parent."""
    a, b = incoming.get("meta") or {}, reply.get("meta") or {}
    own, parent = (("message_id", "in_reply_to") if incoming.get("source") == "gmail"
                   else ("msg_id", "reply_to_msg_id"))
    return (a.get(own) is not None and b.get(parent) is not None
            and str(a[own]) == str(b[parent]) and _spoken(incoming, reply))


def continues(incoming: Row, following: list[Row]) -> int | None:
    """An answer without a reply mark, while the talk has not left the known topic of the message."""
    topics, own = case_links._topics(incoming), (incoming.get("meta") or {}).get("msg_id")
    if not topics or own is None:
        return None
    seen = {str(own)}
    # Telegram time is in seconds: only the message number orders one second.
    for row in sorted(following, key=lambda item: int((item.get("meta") or {}).get("msg_id") or 0)):
        meta = row.get("meta") or {}
        number, parent = meta.get("msg_id"), meta.get("reply_to_msg_id")
        if number is None or int(number) <= int(own):
            continue
        same = row.get("status") == "done" and case_links._topics(row) == topics
        if is_owner(meta.get("sender_id")):
            if (same and not meta.get("external_reply") and (parent is None or str(parent) in seen)
                    and _spoken(incoming, row)):
                return row["id"]
        elif same and case_links.same_scope(incoming, row):
            seen.add(str(number))
        else:
            return None
    return None


def _row(event: EventRow) -> Row:
    return {"id": event.id, "source": event.source, "account": event.account, "status": event.triage_status,
            "meta": event.metadata_, "triage": event.triage_metadata, "content": event.content_text}


async def find(db: AsyncSession, row: Row) -> int | None:
    if row.get("source") not in ("telegram", "gmail") or not row.get("account"):
        return None
    incoming = await db.get(EventRow, row["id"])
    if incoming is None:
        return None
    if row["source"] == "gmail":
        return await _gmail_answer(db, incoming, row)
    for event in await owner_reply_repo.candidates(db, incoming):
        if confirms(row, _row(event)):
            return event.id
    if row["source"] != "telegram" or not case_links._topics(row):
        return None
    return continues(row, [_row(event) for event in await owner_reply_repo.following(db, incoming)])


async def _gmail_answer(db: AsyncSession, incoming: EventRow, row: Row) -> int | None:
    """Follow only direct scoped same-case incoming edges until their own sent answer."""
    pending = [(incoming, row)]
    seen = {incoming.id}
    while pending:
        event, parent = pending.pop(0)
        for candidate in await owner_reply_repo.candidates(db, event):
            child = _row(candidate)
            if confirms(parent, child) and _spoken(row, child):
                return candidate.id
            if (candidate.id not in seen and len(seen) < _GMAIL_CHAIN
                    and case_links.reply_link(parent, child)):
                seen.add(candidate.id)
                pending.append((candidate, child))
    return None
