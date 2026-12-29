"""Hub rights to the Wiki connector `vera/wiki`: read on every call, the reader role comes from the agent's name."""
from __future__ import annotations

from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import telegram_duet as duet
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.hub.names import allowed
from vera_shared.knowledge.scope import Reader, reader_of

PROJECT, UPSTREAM = "vera", "wiki"
HUB_REALM = "wiki_hub"
HUB_PATH = "/mcp/wiki-hub"
AUDIT_KIND = "wiki_hub"
#: Who may be the reader of personal sections. Another hub agent with the right gets `Reader.UNKNOWN`: nothing.
PERSONAL_AGENTS = frozenset({duet.ACTOR, "dot"})
TOOLS = ("wiki_topics", "wiki_topic", "wiki_search", "wiki_section_create", "wiki_note_add", "wiki_note_edit",
         "wiki_note_retract", "wiki_note_history", "wiki_attachment_list", "wiki_attachment_file",
         "wiki_attachment_attach", "wiki_attachment_detach", "wiki_photo_section")


def reader_for(agent: str) -> Reader:
    """DOT is the personal agent only in its own session; the hub names the agent, so that session is implied."""
    return reader_of(agent, "DOT" if agent == "dot" else None)


async def connector_on(db: AsyncSession) -> bool:
    """The `vera/wiki` row is the switch: enabled and pointing at the hub path."""
    row = await db.scalar(select(HubUpstreamRow).where(HubUpstreamRow.project == PROJECT,
                                                       HubUpstreamRow.slug == UPSTREAM))
    return row is not None and row.enabled and urlsplit(row.url or "").path == HUB_PATH


async def hub_agent_may(db: AsyncSession, agent: str) -> bool:
    """True while the connector is on and the agent is enabled and its `allow` covers `vera/wiki`."""
    if not await connector_on(db):
        return False
    row = await db.scalar(select(HubAgentRow).where(HubAgentRow.name == agent, HubAgentRow.enabled.is_(True)))
    return row is not None and allowed(row.allow or (), PROJECT, UPSTREAM)
