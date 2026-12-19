"""Hub rights to the personal Telegram connector: Duet and DOT only, read on every call."""
from __future__ import annotations

from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import telegram_duet as duet
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.hub.names import allowed

PROJECT, UPSTREAM = "personal", "telegram"


async def connector_on(db: AsyncSession) -> bool:
    """The `personal/telegram` row is the switch: enabled and pointing at the hub path."""
    row = await db.scalar(select(HubUpstreamRow).where(HubUpstreamRow.project == PROJECT,
                                                       HubUpstreamRow.slug == UPSTREAM))
    return row is not None and row.enabled and urlsplit(row.url or "").path == duet.HUB_PATH


async def hub_agent_may(db: AsyncSession, agent: str) -> bool:
    """True while the connector is on and the agent is enabled, is Duet or DOT, and may use it."""
    if agent not in duet.HUB_AGENTS or not await connector_on(db):
        return False
    row = await db.scalar(select(HubAgentRow).where(HubAgentRow.name == agent,
                                                    HubAgentRow.enabled.is_(True)))
    return row is not None and allowed(row.allow or (), PROJECT, UPSTREAM)
