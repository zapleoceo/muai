"""Hub rights to the personal Telegram connector: Duet, DOT and the BEER AI editor, read on every call.

A prepared send lives in the family `hub:<agent>:<connector generation>:<agent generation>`.
The generations are the `access_generation` of the connector row and of the agent's row
(migration 109): the database changes them whenever the row or the agent is enabled, disabled,
repointed or its allow list changes, so a send prepared before a revoke never comes back after
the rights are given again.
"""
from __future__ import annotations

from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import telegram_duet as duet
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.hub.names import allowed

PROJECT, UPSTREAM = "personal", "telegram"
#: The editor is Vera's own dashboard, not a client of the Hub: it has no row and no key, only the connector switch.
SERVER_AGENT = 0


def hub_family(agent: str, generation: int, agent_generation: int) -> str:
    return f"{duet.HUB_FAMILY}{agent}:{generation}:{agent_generation}"


def family_agent(family: str) -> str | None:
    """The agent of a hub family (`hub:<agent>:<gen>:<agent gen>`), or None for other families."""
    if not family.startswith(duet.HUB_FAMILY):
        return None
    return family[len(duet.HUB_FAMILY):].partition(":")[0] or None


async def connector_generation(db: AsyncSession) -> int | None:
    """Generation of the `personal/telegram` row while it is the switch that is on, else None."""
    row = await db.scalar(select(HubUpstreamRow).where(HubUpstreamRow.project == PROJECT,
                                                       HubUpstreamRow.slug == UPSTREAM))
    if row is None or not row.enabled or urlsplit(row.url or "").path != duet.HUB_PATH:
        return None
    return row.access_generation


async def connector_on(db: AsyncSession) -> bool:
    return await connector_generation(db) is not None


async def agent_generation(db: AsyncSession, agent: str) -> int | None:
    """Generation of the hub agent while it is enabled and may use the connector, else None."""
    if not duet.hub_operations(agent) or not await connector_on(db):
        return None
    if agent == duet.EDITOR:
        return SERVER_AGENT
    row = await db.scalar(select(HubAgentRow).where(HubAgentRow.name == agent,
                                                    HubAgentRow.enabled.is_(True)))
    if row is None or not allowed(row.allow or (), PROJECT, UPSTREAM):
        return None
    return row.access_generation


async def hub_agent_may(db: AsyncSession, agent: str) -> bool:
    """True while the connector is on and the agent is enabled, known here (`hub_operations`), and may use it."""
    return await agent_generation(db, agent) is not None


async def family_current(db: AsyncSession, family: str) -> bool:
    """A hub send may go on only under the generations it was prepared in, while the agent may."""
    agent = family_agent(family)
    generation = await connector_generation(db)
    if agent is None or generation is None:
        return False
    mine = await agent_generation(db, agent)
    return mine is not None and family == hub_family(agent, generation, mine)
