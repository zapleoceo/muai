"""Вход в хаб по OAuth-гранту Веры: ресурс `/hub/mcp` (T1 §18.2 п.2, Duet и DOT).

Грант выпускает OAuth-сервер `vera3-mcp` (мир `hub`), хаб читает его из той же
`room_oauth_grants` по sha256 и находит агента хаба с именем субъекта гранта.
"""
from __future__ import annotations

import json

from sqlalchemy import select

from vera_shared import flags
from vera_shared import telegram_duet as duet
from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubAgentRow
from vera_shared.db.models_room_oauth import RoomOAuthGrant
from vera_shared.db.oauth_grants import grant_alive, grant_hash

HUB = "hub"
HUB_PATH = "/hub/mcp"
HUB_RESOURCE = f"{duet.OAUTH_ORIGIN}{HUB_PATH}"
HUB_SCOPES = ["hub:use"]
HUB_METADATA_PATH = f"/.well-known/oauth-protected-resource{HUB_PATH}"
HUB_METADATA_URL = f"{duet.OAUTH_ORIGIN}{HUB_METADATA_PATH}"


def hub_actors() -> frozenset[str]:
    """Кому владелец выдаёт хаб по OAuth: по ТЗ #12805 — Duet и DOT."""
    raw = flags.text("HUB_OAUTH_ACTORS")
    return frozenset(filter(None, (x.strip() for x in raw.split(","))))


def hub_challenge() -> str:
    return f'Bearer resource_metadata="{HUB_METADATA_URL}", scope="{" ".join(HUB_SCOPES)}"'


async def grant_identity(token: str) -> tuple[HubAgentRow, str | None] | None:
    """Включённый агент хаба по живому OAuth-гранту ресурса хаба, иначе None."""
    async with get_session() as session:
        row = await session.get(RoomOAuthGrant, grant_hash(token))
        if not grant_alive(row) or row.kind != "access" or row.actor not in hub_actors():
            return None
        data = json.loads(row.data_json)
        if data.get("resource") != HUB_RESOURCE or not set(HUB_SCOPES) <= set(data.get("scopes") or []):
            return None
        found = await session.execute(select(HubAgentRow).where(
            HubAgentRow.name == row.actor, HubAgentRow.enabled.is_(True)))
        agent = found.scalar_one_or_none()
        return (agent, row.family_id) if agent is not None else None


async def agent_by_grant(token: str) -> HubAgentRow | None:
    identity = await grant_identity(token)
    return identity[0] if identity else None
