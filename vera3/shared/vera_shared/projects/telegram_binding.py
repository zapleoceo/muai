"""BEER AI belongs to an owner-bound Telegram group, never to a name or model guess."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow
from vera_shared.db.models import ProjectMembershipRow as Member
from vera_shared.projects.rules import BEER_AI, chat_key
from vera_shared.telegram_accounts import telegram_account

OWNER_SOURCE = "owner:beer-ai"


def primary_group(account: str | None, meta: dict[str, Any]) -> str | None:
    # Supergroups have is_group=False. chat_kind covers both live and backfilled messages.
    if account != telegram_account("primary") or meta.get("chat_kind") != "group":
        return None
    peer = meta.get("chat_id")
    if type(peer) not in (int, str):
        return None
    try:
        return str(chat_key(peer)) if int(peer) else None
    except (TypeError, ValueError):
        return None


async def bound_groups(db: AsyncSession, keys: Iterable[str]) -> set[str]:
    chats = set(keys)
    if not chats:
        return set()
    owned, conflicting = set(), set()
    for key, project, source in await db.execute(
        select(Member.key, Member.project, Member.source).where(Member.kind == "chat", Member.key.in_(chats))
    ):
        if project == BEER_AI and source == OWNER_SOURCE:
            owned.add(key)
        else:
            conflicting.add(key)
    return owned - conflicting


async def verified_events(db: AsyncSession, ids: list[int]) -> set[int]:
    """Recheck the binding when extracting facts, including for previously imported events."""
    if not ids:
        return set()
    rows = await db.execute(select(EventRow.id, EventRow.account, EventRow.metadata_).where(
        EventRow.id.in_(ids), EventRow.source == "telegram"))
    chats = {ident: key for ident, account, meta in rows if (key := primary_group(account, meta or {}))}
    verified = await bound_groups(db, chats.values())
    return {ident for ident, key in chats.items() if key in verified}
