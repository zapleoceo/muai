"""Hub rights to the personal Telegram connector: Duet and DOT only, read on every call."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import telegram_duet as duet
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.hub.names import allowed

PROJECT, UPSTREAM = "personal", "telegram"


async def hub_agent_may(db: AsyncSession, agent: str) -> bool:
    """True while the hub agent is enabled, is Duet or DOT, and its allow list covers the connector."""
    if agent not in duet.HUB_AGENTS:
        return False
    row = await db.scalar(select(HubAgentRow).where(HubAgentRow.name == agent,
                                                    HubAgentRow.enabled.is_(True)))
    return row is not None and allowed(row.allow or (), PROJECT, UPSTREAM)
