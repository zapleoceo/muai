"""Reply drafts Vera wrote for the owner by a reaction rule, waiting for his button.

They live in telegram_duet_pending under their own client and statuses, so the Claude
Duet queries (which select pending/approved/sending or the pinned client) never see them.
The text is encrypted with the duet key and cleared on every final state; the target
chat is the one the message came from, fixed when the draft is created.
"""
from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import crypto
from vera_shared.db import duet_pending as pending
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetPendingSend
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_react import TelegramReactRule
from vera_shared.timeutil import utc_naive_now

CLIENT = "vera-react"
AUDIT_KIND = "telegram_react"
TTL = timedelta(minutes=60)
DRAFT = "react_draft"
EDITING = "react_editing"
APPROVED = "react_approved"
SENDING = "react_sending"
OPEN = (DRAFT, EDITING, APPROVED, SENDING)
FINAL = ("sent", "failed", "unknown", "skipped", "expired", "revoked", "rejected")
Draft = pending.Pending


def rule_id_of(grant_family: str) -> int:
    return int(grant_family.removeprefix("react:"))


async def create(rule_id: int, chat_id: int, chat_title: str, reply_to: int | None,
                 text: str) -> Draft:
    now = utc_naive_now()
    row = DuetPendingSend(id=secrets.token_hex(16), client_id=CLIENT,
                          grant_family=f"react:{rule_id}", chat_id=chat_id,
                          chat_title=chat_title[:256], reply_to=reply_to,
                          text=crypto.encrypt(text, secret=pending._key()),
                          payload_hash=pending.payload_hash(chat_id, reply_to, text),
                          status=DRAFT, created_at=now, expires_at=now + TTL)
    async with get_session() as db:
        db.add(row)
        await db.flush()
        return pending._snapshot(row)


async def _row(db: AsyncSession, draft_id: str) -> DuetPendingSend | None:
    row = await db.get(DuetPendingSend, draft_id)
    return row if row is not None and row.client_id == CLIENT else None


async def get(draft_id: str) -> Draft | None:
    async with get_session() as db:
        row = await _row(db, draft_id)
        return pending._snapshot(row) if row else None


async def _move(db: AsyncSession, draft_id: str, frm: str, to: str, **values: object) -> bool:
    if to in FINAL:
        values["text"] = None
    done = await db.execute(update(DuetPendingSend).where(
        DuetPendingSend.id == draft_id, DuetPendingSend.client_id == CLIENT,
        DuetPendingSend.status == frm).values(status=to, **values))
    return done.rowcount == 1


async def shown(draft_id: str, notice_message_id: int) -> None:
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == draft_id, DuetPendingSend.client_id == CLIENT,
            DuetPendingSend.status == DRAFT).values(notice_message_id=notice_message_id))


async def _rule_live(db: AsyncSession, rule_id: int) -> bool:
    rule = await db.get(TelegramReactRule, rule_id)
    return rule is not None and rule.enabled and rule.action == "draft"


async def decide(draft_id: str, notice_message_id: int, kind: str) -> str:
    """One owner press on the draft message: kind send/skip/edit → approved/skipped/editing,
    or "revoked" (rule gone or off) or "stale"."""
    async with get_session() as db:
        row = await _row(db, draft_id)
        if (row is None or row.status != DRAFT or row.notice_message_id != notice_message_id
                or row.expires_at <= utc_naive_now()):
            return "stale"
        if kind == "skip":
            return "skipped" if await _move(db, draft_id, DRAFT, "skipped") else "stale"
        if kind == "send" and not await _rule_live(db, rule_id_of(row.grant_family)):
            return "revoked" if await _move(db, draft_id, DRAFT, "revoked") else "stale"
        to = APPROVED if kind == "send" else EDITING
        moved = await _move(db, draft_id, DRAFT, to, decided_at=utc_naive_now())
        return to if moved else "stale"


async def awaiting_edit(draft_id: str, prompt_message_id: int) -> None:
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == draft_id, DuetPendingSend.status == EDITING).values(
            notice_message_id=prompt_message_id))


def _editing(prompt_message_id: int) -> Select[tuple[DuetPendingSend]]:
    return select(DuetPendingSend).where(
        DuetPendingSend.client_id == CLIENT, DuetPendingSend.status == EDITING,
        DuetPendingSend.notice_message_id == prompt_message_id,
        DuetPendingSend.expires_at > utc_naive_now())


async def is_editing(prompt_message_id: int) -> bool:
    async with get_session() as db:
        return await db.scalar(_editing(prompt_message_id)) is not None


async def replace_text(prompt_message_id: int, text: str) -> Draft | None:
    """The owner's reply to the edit prompt becomes the draft; None if no such open edit."""
    async with get_session() as db:
        row = await db.scalar(_editing(prompt_message_id))
        if row is None:
            return None
        moved = await _move(db, row.id, EDITING, DRAFT, notice_message_id=None,
                            text=crypto.encrypt(text, secret=pending._key()),
                            payload_hash=pending.payload_hash(row.chat_id, row.reply_to, text))
        if not moved:
            return None
        await db.refresh(row)
        return pending._snapshot(row)


async def take_approved(draft_id: str) -> Draft | None:
    """approved → sending, once; None for anything else."""
    async with get_session() as db:
        row = await _row(db, draft_id)
        if row is None or row.status != APPROVED:
            return None
        snapshot = pending._snapshot(row)
        return snapshot if await _move(db, draft_id, APPROVED, SENDING) else None


async def final_check(draft_id: str) -> str | None:
    """Right before Telegram: None if still sendable, else "revoked" or "expired"."""
    async with get_session() as db:
        row = await _row(db, draft_id)
        if row is None or row.status != SENDING:
            return "revoked"
        if row.expires_at <= utc_naive_now():
            return "expired"
        if not await _rule_live(db, rule_id_of(row.grant_family)):
            return "revoked"
        return None


async def settle(draft_id: str, status: str, message_id: int | None = None) -> None:
    if status not in FINAL:
        raise ValueError(f"not a final status: {status}")
    async with get_session() as db:
        await db.execute(update(DuetPendingSend).where(
            DuetPendingSend.id == draft_id, DuetPendingSend.client_id == CLIENT).values(
            status=status, text=None, message_id=message_id))


async def expire_overdue() -> list[Draft]:
    """Past TTL: stuck mid-send → unknown, anything else open → expired; text cleared."""
    now = utc_naive_now()
    async with get_session() as db:
        rows = (await db.scalars(select(DuetPendingSend).where(
            DuetPendingSend.client_id == CLIENT, DuetPendingSend.status.in_(OPEN),
            DuetPendingSend.expires_at <= now))).all()
        expired = []
        for row in rows:
            final = "unknown" if row.status == SENDING else "expired"
            if await _move(db, row.id, row.status, final):
                expired.append(pending._snapshot(row))
        return expired


async def record_send(item: Draft, status: str, message_id: int | None) -> None:
    """Audit of an owner-approved draft send: ids and outcome, never the text."""
    async with get_session() as db:
        db.add(McpAuditRow(client=CLIENT, tool="react_send", target_kind=AUDIT_KIND,
                           target_id=item.chat_id,
                           args={"draft": item.id, "rule": rule_id_of(item.grant_family)},
                           status=status,
                           after={"message_id": message_id} if message_id is not None else None))
