"""Serialize bounded Telegram operations and keep only delivery metadata."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select, update

from vera_shared import telegram_duet as duet
from vera_shared.db.duet_grants import DuetGrant, current_grant
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_room_oauth import RoomOAuthClient
from vera_shared.timeutil import utc_naive_now

KIND = "telegram_duet"
READ_PER_MINUTE = 40
SEND_PER_MINUTE = 5


class Denied(Exception):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


async def check_scope(token: str, operation: str) -> DuetGrant:
    async with get_session() as db:
        grant = await current_grant(db, token)
        if grant is None:
            raise Denied(401, "invalid_grant")
        if duet.OPERATIONS[operation] not in grant.scopes:
            raise Denied(403, "insufficient_scope")
        return grant


async def reserve(token: str, operation: str, chat_id: int | None) -> int:
    async with get_session() as db:
        # A write lock on the single registered client serializes quota and request
        # IDs across workers, refreshes and restarts, including in SQLite tests.
        client = RoomOAuthClient.client_id
        await db.execute(update(RoomOAuthClient).where(client == duet.pinned_client())
                         .values(client_id=client))
        grant = await current_grant(db, token)
        if grant is None:
            raise Denied(401, "invalid_grant")
        if duet.OPERATIONS[operation] not in grant.scopes:
            raise Denied(403, "insufficient_scope")

        owner = (McpAuditRow.target_kind == KIND, McpAuditRow.client == duet.ACTOR)
        # Each prepare pings the owner's phone, so it has the small quota.
        preparing = operation == "prepare"
        used = await db.scalar(select(func.count(McpAuditRow.id)).where(
            *owner, McpAuditRow.created_at >= utc_naive_now() - timedelta(minutes=1),
            McpAuditRow.tool == "prepare" if preparing
            else McpAuditRow.tool.notin_(("prepare", "send"))))
        if (used or 0) >= (SEND_PER_MINUTE if preparing else READ_PER_MINUTE):
            raise Denied(429, "rate_limited")

        row = McpAuditRow(client=duet.ACTOR, tool=operation, target_kind=KIND,
                          target_id=chat_id, args={}, status="started")
        db.add(row)
        await db.flush()
        return row.id


async def finish(audit_id: int, status: str, message_id: int | None = None) -> None:
    async with get_session() as db:
        await db.execute(update(McpAuditRow).where(McpAuditRow.id == audit_id,
                                                    McpAuditRow.target_kind == KIND).values(
            status=status, after={"message_id": message_id} if message_id is not None else None))


async def record_owner_send(chat_id: int, pending_id: str, status: str,
                            message_id: int | None) -> None:
    """Journal of a send the owner approved in the bot: ids and outcome, never the text."""
    async with get_session() as db:
        db.add(McpAuditRow(client=duet.ACTOR, tool="send", target_kind=KIND, target_id=chat_id,
                           args={"pending": pending_id}, status=status,
                           after={"message_id": message_id} if message_id is not None else None))
