"""Prove a received Gmail copy of an already ingested owner's exact sent reply."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.inbox import owner_reply_repo
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.read_policy import work_source
from vera_shared.inbox.routing import JIRA_ONLY
from vera_shared.inbox.runtime_rapid import case_links
from vera_shared.ingest.envelope import parse_content


def _row(event: EventRow) -> Row:
    return {"id": event.id, "source": event.source, "account": event.account, "project": event.project,
            "meta": event.metadata_ or {}, "content": event.content_text}


def _body(row: Row) -> str:
    return " ".join(parse_content(row.get("content")).body.split())


def _received_sender(row: Row) -> str | None:
    meta = row.get("meta") or {}
    sender = case_links.mail_sender(meta)
    account = str(row.get("account") or "").casefold()
    if (row.get("source") != "gmail" or row.get("project") in JIRA_ONLY or not account
            or work_source(row, set()) or not sender or sender == account
            or meta.get("direction") != "received" or meta.get("author_role") != "counterparty"
            or account not in case_links.mail_addresses(meta.get("to"))
            or not all(case_links.mail_id(meta, k) for k in ("message_id", "in_reply_to"))
            or not meta.get("thread_id")):
        return None
    return sender


def matches(sent: Row, received: Row) -> bool:
    """An identical sent message, including its independent parent, participants and actual body."""
    sender = _received_sender(received)
    a, b = sent.get("meta") or {}, received.get("meta") or {}
    body = _body(sent)
    return bool(sender and sent.get("source") == "gmail" and sent.get("project") not in JIRA_ONLY
                and not work_source(sent, set()) and sender == str(sent.get("account") or "").casefold()
                and sender == case_links.mail_sender(a) and a.get("direction") == "sent"
                and a.get("author_role") == "self" and a.get("gmail_sent") is True and a.get("thread_id")
                and all(case_links.mail_id(a, k) == case_links.mail_id(b, k)
                        for k in ("message_id", "in_reply_to"))
                and case_links.mail_addresses(a.get("to")) == case_links.mail_addresses(b.get("to"))
                and body and body == _body(received))


async def find(db: AsyncSession, row: Row) -> int | None:
    sender = _received_sender(row)
    if not sender:
        return None
    item = await db.get(EventRow, row["id"])
    if not item:
        return None
    hits = [event.id for event in await owner_reply_repo.same_mail(db, item, {sender}, sent=True)
            if matches(_row(event), row)]
    return hits[0] if len(hits) == 1 else None


async def before_route(row: Row) -> int | None:
    if not _received_sender(row):
        return None
    async with get_session() as db:
        return await find(db, row)


async def refs(db: AsyncSession, reply: int) -> list[int]:
    """Find stored received copies of the exact sent reply even when its card opens later."""
    sent = await db.get(EventRow, reply)
    if not sent or sent.source != "gmail" or sent.triage_status != "done":
        return []
    accounts = case_links.mail_addresses((sent.metadata_ or {}).get("to"))
    return [event.id for event in await owner_reply_repo.same_mail(db, sent, accounts, sent=False)
            if matches(_row(sent), _row(event))]
