"""Hub rights to the personal Telegram connector: Duet and DOT only, read on every call.

A prepared send lives in the family `hub:<agent>:<generation>`. The generation is the connector
row's `access_generation` (migration 109): the database changes it whenever the row is enabled,
disabled or repointed, so a send prepared before a disable never comes back after the re-enable.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import telegram_duet as duet
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.hub.names import allowed

PROJECT, UPSTREAM = "personal", "telegram"


def hub_family(agent: str, generation: int) -> str:
    return f"{duet.HUB_FAMILY}{agent}:{generation}"


def family_agent(family: str) -> str | None:
    """The agent of a hub family (`hub:<agent>:<generation>`), or None for other families."""
    if not family.startswith(duet.HUB_FAMILY):
        return None
    return family[len(duet.HUB_FAMILY):].rpartition(":")[0] or None


async def connector_generation(db: AsyncSession) -> int | None:
    """Generation of the `personal/telegram` row while it is the switch that is on, else None."""
    row = await db.scalar(select(HubUpstreamRow).where(HubUpstreamRow.project == PROJECT,
                                                       HubUpstreamRow.slug == UPSTREAM))
    if row is None or not row.enabled or urlsplit(row.url or "").path != duet.HUB_PATH:
        return None
    return row.access_generation


async def connector_on(db: AsyncSession) -> bool:
    return await connector_generation(db) is not None


async def hub_agent_may(db: AsyncSession, agent: str) -> bool:
    """True while the connector is on and the agent is enabled, is Duet or DOT, and may use it."""
    if agent not in duet.HUB_AGENTS or not await connector_on(db):
        return False
    row = await db.scalar(select(HubAgentRow).where(HubAgentRow.name == agent,
                                                    HubAgentRow.enabled.is_(True)))
    return row is not None and allowed(row.allow or (), PROJECT, UPSTREAM)


async def family_current(db: AsyncSession, family: str) -> bool:
    """A hub send may go on only under the generation it was prepared in, while the agent may."""
    agent = family_agent(family)
    generation = await connector_generation(db)
    return (agent is not None and generation is not None
            and family == hub_family(agent, generation) and await hub_agent_may(db, agent))
