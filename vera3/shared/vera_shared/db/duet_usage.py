"""Serialize bounded Telegram operations and keep only delivery metadata."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import telegram_duet as duet
from vera_shared.db.duet_grants import DuetGrant, current_grant, hub_grant
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_room_oauth import RoomOAuthClient
from vera_shared.timeutil import utc_naive_now

KIND = "telegram_duet"
READ_PER_MINUTE = 40
SEND_PER_MINUTE = 5
FILES_PER_HOUR = 10  # one file on the owner's request, never an export
SENDING = ("prepare", "send", "send_direct")


def direct_limits() -> tuple[int, int]:
    """Direct sends per minute and per day for the connector, from env."""
    return (int(os.getenv("TELEGRAM_DUET_DIRECT_PER_MINUTE", "10")),
            int(os.getenv("TELEGRAM_DUET_DIRECT_PER_DAY", "100")))


class Denied(Exception):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass(frozen=True)
class HubCaller:
    """A hub agent (Duet or DOT) vouched for by the internal hub path instead of an OAuth bearer."""
    agent: str


async def _grant(db: AsyncSession, who: str | HubCaller) -> DuetGrant | None:
    if isinstance(who, HubCaller):
        return await hub_grant(db, who.agent)
    return await current_grant(db, who)


async def check_scope(token: str | HubCaller, operation: str) -> DuetGrant:
    async with get_session() as db:
        grant = await _grant(db, token)
        if grant is None:
            raise Denied(401, "invalid_grant")
        if duet.OPERATIONS[operation] not in grant.scopes:
            raise Denied(403, "insufficient_scope")
        return grant


async def reserve(token: str | HubCaller, operation: str, chat_id: int | None) -> int:
    async with get_session() as db:
        # A write lock on the single registered client serializes quota and request
        # IDs across workers, refreshes and restarts, including in SQLite tests.
        client = RoomOAuthClient.client_id
        await db.execute(update(RoomOAuthClient).where(client == duet.pinned_client())
                         .values(client_id=client))
        grant = await _grant(db, token)
        if grant is None:
            raise Denied(401, "invalid_grant")
        if duet.OPERATIONS[operation] not in grant.scopes:
            raise Denied(403, "insufficient_scope")

        if operation == "send_direct":
            await _within_direct_limits(db)
        else:
            await _within_minute_quota(db, operation)
        if operation == "file":
            files = await db.scalar(_used(timedelta(hours=1), McpAuditRow.tool == "file"))
            if (files or 0) >= FILES_PER_HOUR:
                raise Denied(429, "file_limit_per_hour")

        row = McpAuditRow(client=duet.ACTOR, tool=operation, target_kind=KIND,
                          target_id=chat_id,
                          args={"hub": token.agent} if isinstance(token, HubCaller) else {},
                          status="started")
        db.add(row)
        await db.flush()
        return row.id


def _used(since: timedelta, *where: object) -> object:
    return select(func.count(McpAuditRow.id)).where(
        McpAuditRow.target_kind == KIND, McpAuditRow.client == duet.ACTOR,
        McpAuditRow.created_at >= utc_naive_now() - since, *where)


async def _within_minute_quota(db: AsyncSession, operation: str) -> None:
    # Each prepare pings the owner's phone, so it has the small quota.
    preparing = operation == "prepare"
    used = await db.scalar(_used(timedelta(minutes=1), McpAuditRow.tool == "prepare" if preparing
                                 else McpAuditRow.tool.notin_(SENDING)))
    if (used or 0) >= (SEND_PER_MINUTE if preparing else READ_PER_MINUTE):
        raise Denied(429, "rate_limited")


async def _within_direct_limits(db: AsyncSession) -> None:
    """Counted per connector (actor and pinned client), so refreshing the token resets nothing."""
    per_minute, per_day = direct_limits()
    direct = McpAuditRow.tool == "send_direct"
    if (await db.scalar(_used(timedelta(minutes=1), direct)) or 0) >= per_minute:
        raise Denied(429, "direct_send_limit_per_minute")
    if (await db.scalar(_used(timedelta(days=1), direct)) or 0) >= per_day:
        raise Denied(429, "direct_send_limit_per_day")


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
