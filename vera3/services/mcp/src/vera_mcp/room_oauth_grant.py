"""Room OAuth grant primitives: hashed storage key, expiry, liveness and the access view."""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from mcp.server.auth.provider import AccessToken
from vera_shared.room.source_kind import AGENT

from vera_mcp.oauth_models import RoomOAuthGrant


class RoomAccessToken(AccessToken):
    source_kind: str = AGENT


def grant_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def expiry_after(seconds: int) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def grant_alive(row: RoomOAuthGrant | None) -> bool:
    if row is None:
        return False
    dt = row.expires_at
    if dt.tzinfo is None:  # SQLite in unit tests
        dt = dt.replace(tzinfo=UTC)
    return dt > datetime.now(UTC)
