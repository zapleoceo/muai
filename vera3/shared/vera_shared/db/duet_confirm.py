"""One-time owner confirmation of a single Telegram send, stored without the message text.

The prepared row keeps only hashes: the confirm id hash finds it, and an HMAC keyed by
the confirm id binds chat, reply and text. Without the id the hash proves nothing, so
the journal never holds a readable body; confirm must repeat exactly what was previewed.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta

from sqlalchemy import select, update

from vera_shared import telegram_duet as duet
from vera_shared.db.duet_usage import KIND, Denied
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.timeutil import utc_naive_now

CONFIRM_TTL = timedelta(minutes=10)
PREPARE = "prepare"


def confirm_hash(confirm_id: str) -> str:
    return hashlib.sha256(confirm_id.encode()).hexdigest()


def payload_mac(confirm_id: str, chat_id: int, reply_to: int | None, text: str) -> str:
    message = f"{chat_id}\x00{reply_to or ''}\x00{text}".encode()
    return hmac.new(confirm_id.encode(), message, hashlib.sha256).hexdigest()


async def arm(audit_id: int, chat_id: int, reply_to: int | None, text: str) -> tuple[str, datetime]:
    """Turn the reserved prepare row into a pending confirmation; returns (confirm_id, expiry)."""
    confirm_id = secrets.token_urlsafe(24)
    expires = utc_naive_now() + CONFIRM_TTL
    async with get_session() as db:
        await db.execute(update(McpAuditRow).where(
            McpAuditRow.id == audit_id, McpAuditRow.target_kind == KIND,
            McpAuditRow.tool == PREPARE).values(
            status="pending",
            args={"confirm": confirm_hash(confirm_id), "expires": expires.isoformat(),
                  "mac": payload_mac(confirm_id, chat_id, reply_to, text)}))
    return confirm_id, expires


async def consume(confirm_id: str, chat_id: int, reply_to: int | None, text: str) -> int:
    """Burn a pending confirmation exactly once; any mismatch also burns it."""
    async with get_session() as db:
        row = await db.scalar(select(McpAuditRow).where(
            McpAuditRow.target_kind == KIND, McpAuditRow.client == duet.ACTOR,
            McpAuditRow.tool == PREPARE,
            McpAuditRow.args["confirm"].as_string() == confirm_hash(confirm_id)).limit(1))
        if row is None or row.status != "pending":
            raise Denied(409, "confirm_invalid")
        args = dict(row.args or {})
        if datetime.fromisoformat(str(args.get("expires"))) <= utc_naive_now():
            outcome, refusal = "expired", Denied(409, "confirm_expired")
        elif not hmac.compare_digest(str(args.get("mac")),
                                     payload_mac(confirm_id, chat_id, reply_to, text)):
            outcome, refusal = "mismatch", Denied(409, "confirm_mismatch")
        else:
            outcome, refusal = "confirmed", None
        burned = await db.execute(update(McpAuditRow).where(
            McpAuditRow.id == row.id, McpAuditRow.status == "pending").values(status=outcome))
        if burned.rowcount != 1:
            raise Denied(409, "confirm_invalid")
    if refusal is not None:
        raise refusal
    return row.id
