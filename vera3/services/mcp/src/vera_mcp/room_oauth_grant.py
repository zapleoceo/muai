"""Room OAuth grant primitives (shared with the Telegram resource server) and the access view."""
from __future__ import annotations

from mcp.server.auth.provider import AccessToken
from vera_shared.db.oauth_grants import expiry_after, grant_alive, grant_hash
from vera_shared.room.source_kind import AGENT

__all__ = ["RoomAccessToken", "expiry_after", "grant_alive", "grant_hash"]


class RoomAccessToken(AccessToken):
    source_kind: str = AGENT
