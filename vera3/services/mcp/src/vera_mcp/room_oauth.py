"""Opt-in OAuth authorization server for the *room* MCP realm only.

No OAuth route or token is enabled until ROOM_OAUTH_ENABLED=1. The dashboard
handles human consent; this MCP service never receives its owner-cookie key.
Opaque bearer values are hashed in Postgres. DCR client metadata uses a
dedicated ROOM_OAUTH_KEY.

Config and DCR limits live in `room_oauth_config`, grant primitives in
`room_oauth_grant`, the dashboard consent steps in `room_oauth_consent`;
every public name is re-exported here.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import uuid
from datetime import UTC, datetime
from urllib.parse import urlencode, urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthClientInformationFull,
    OAuthToken,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from sqlalchemy import delete, select
from vera_shared import telegram_duet as duet
from vera_shared.crypto import decrypt, encrypt
from vera_shared.db.duet_grants import current_grant
from vera_shared.db.engine import get_session
from vera_shared.room.source_kind import AGENT

from vera_mcp.auth import load_room_tokens, match_token
from vera_mcp.oauth_models import RoomOAuthClient, RoomOAuthGrant
from vera_mcp.oauth_realms import (
    HUB,
    MEMORY,
    RESOURCES,
    ROOM,
    actors_for,
    public_client_hosts,
    realm_of_resource,
    requested_realm,
)
from vera_mcp.room_oauth_config import (
    ACCESS_SECONDS,
    CODE_SECONDS,
    INTERNAL_AGENTS,
    MAX_CLIENT_METADATA_BYTES,
    MAX_CLIENT_NAME,
    MAX_REDIRECT_URI_LEN,
    MAX_REDIRECT_URIS,
    PENDING_SECONDS,
    PUBLIC_ORIGIN,
    REFRESH_SECONDS,
    RESOURCE,
    SCOPES,
    allowed_actors,
    allowed_redirect_hosts,
    check_client_size,
    configured_agents,
    enabled,
    settings,
    validate_config,
)
from vera_mcp.room_oauth_consent import RoomOAuthConsentMixin
from vera_mcp.room_oauth_grant import (
    RoomAccessToken,
    expiry_after,
    grant_alive,
    grant_hash,
)
from vera_mcp.room_source_kind import static_source_kind

__all__ = [
    "ACCESS_SECONDS", "CODE_SECONDS", "INTERNAL_AGENTS", "MAX_CLIENT_METADATA_BYTES",
    "MAX_CLIENT_NAME", "MAX_REDIRECT_URIS", "MAX_REDIRECT_URI_LEN", "PENDING_SECONDS",
    "PUBLIC_ORIGIN", "PURGE_BATCH", "REFRESH_SECONDS", "RESOURCE", "SCOPES",
    "RoomOAuthProvider", "allowed_actors", "allowed_redirect_hosts", "configured_agents",
    "enabled", "purge_expired_grants", "settings", "validate_config",
]

log = logging.getLogger(__name__)

PURGE_BATCH = 500


async def purge_expired_grants(limit: int = PURGE_BATCH) -> int:
    """Delete up to `limit` expired grants in a short transaction of its own; never raises.

    Rows are taken in one fixed order (expires_at, token_hash) with FOR UPDATE SKIP
    LOCKED: concurrent sign-ins skip each other's rows instead of waiting in a cycle
    (deadlock on POST /token, 25.12). Runs after the token is issued and committed, so
    a cleanup failure only lands in the log — by exception type, never with values.
    """
    try:
        async with get_session() as db:
            now = datetime.now(UTC)
            hashes = list((await db.scalars(
                select(RoomOAuthGrant.token_hash)
                .where(RoomOAuthGrant.expires_at < now)
                .order_by(RoomOAuthGrant.expires_at, RoomOAuthGrant.token_hash)
                .limit(limit)
                .with_for_update(skip_locked=True))).all())
            if not hashes:
                return 0
            await db.execute(delete(RoomOAuthGrant).where(
                RoomOAuthGrant.token_hash.in_(hashes), RoomOAuthGrant.expires_at < now))
            return len(hashes)
    except Exception as exc:
        # Cleanup must never fail a sign-in; the next one retries it.
        log.warning("room OAuth expired-grant cleanup failed: %s", type(exc).__name__)
        return 0


def _issuable(client_id: str, actor: str | None, resource: str | None) -> bool:
    """Whether this client may still receive tokens for this actor and resource."""
    realm = realm_of_resource(resource)
    return (realm is not None and actor in actors_for(realm)
            and bool(duet.client_for_realm(realm, client_id)))


class RoomOAuthProvider(RoomOAuthConsentMixin):
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        async with get_session() as db:
            row = await db.get(RoomOAuthClient, client_id)
            if row is None:
                return None
            return OAuthClientInformationFull.model_validate_json(
                decrypt(row.encrypted_info, secret=os.environ["ROOM_OAUTH_KEY"]))

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.client_id:
            raise RegistrationError("invalid_client_metadata", "Client id required")
        check_client_size(client_info)
        parsed = [urlparse(str(uri)) for uri in client_info.redirect_uris or []]
        hosts = [p.hostname for p in parsed]
        if not parsed or any(
                p.scheme != "https" or p.username or p.password or p.fragment
                or p.hostname not in allowed_redirect_hosts() for p in parsed):
            raise RegistrationError("invalid_redirect_uri", "Redirect host is not approved")
        # Публичный клиент (без секрета) — только для callback-хостов, которые так
        # регистрируются (claude.ai); код ему защищает обязательный PKCE S256.
        if not client_info.client_secret and (
                client_info.token_endpoint_auth_method != "none"
                or any(host not in public_client_hosts() for host in hosts)):
            raise RegistrationError("invalid_client_metadata", "Confidential client required")
        async with get_session() as db:
            db.add(RoomOAuthClient(
                client_id=client_info.client_id,
                encrypted_info=encrypt(client_info.model_dump_json(),
                                       secret=os.environ["ROOM_OAUTH_KEY"]),
            ))

    async def authorize(self, client: OAuthClientInformationFull,
                        params: AuthorizationParams) -> str:
        realm, scopes = requested_realm(params.resource, params.scopes)
        if not actors_for(realm) or not duet.client_for_realm(realm, client.client_id):
            raise AuthorizeError("access_denied", f"No agent may receive the {realm} realm")
        if realm == duet.TELEGRAM and str(params.redirect_uri) != duet.CALLBACK:
            raise AuthorizeError("access_denied", "Unrecognized Telegram connector callback")
        ticket = secrets.token_urlsafe(32)
        data = params.model_copy(update={
            "resource": RESOURCES[realm],
            "scopes": scopes}).model_dump(mode="json")
        async with get_session() as db:
            db.add(RoomOAuthGrant(
                token_hash=grant_hash(ticket), kind="pending", client_id=client.client_id,
                data_json=json.dumps(data), expires_at=expiry_after(PENDING_SECONDS),
            ))
        await purge_expired_grants()
        return f"{PUBLIC_ORIGIN}/room/oauth/consent?{urlencode({'ticket': ticket})}"

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        async with get_session() as db:
            row = await db.get(RoomOAuthGrant, grant_hash(authorization_code))
            if not grant_alive(row) or row.kind != "code" or row.client_id != client.client_id:
                return None
            return AuthorizationCode.model_validate({"code": authorization_code,
                                                      **json.loads(row.data_json)})

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        # The SDK's TokenError is a frozen dataclass: raised inside `get_session()`,
        # contextlib's re-raise assigns __traceback__ and turns a 400 into a 500. So the
        # session only records the refusal; it is raised after the block has exited.
        refusal: str | None = None
        async with get_session() as db:
            row = await db.get(RoomOAuthGrant, grant_hash(authorization_code.code),
                               with_for_update=True)
            if (not grant_alive(row) or row.kind != "code" or row.client_id != client.client_id
                    or not _issuable(client.client_id, row.actor, authorization_code.resource)):
                refusal = "invalid_grant"
            else:
                await db.delete(row)
                await db.flush()
                token = await self._issue(db, client.client_id, row.actor,
                                          authorization_code.scopes,
                                          authorization_code.resource, row.source_kind)
        if refusal:
            raise TokenError(refusal)
        await purge_expired_grants()
        return token

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        async with get_session() as db:
            row = await db.get(RoomOAuthGrant, grant_hash(refresh_token))
            if not grant_alive(row) or row.kind != "refresh" or row.client_id != client.client_id:
                return None
            data = json.loads(row.data_json)
            return RefreshToken(token=refresh_token, client_id=row.client_id,
                                scopes=data["scopes"],
                                expires_at=int(row.expires_at.replace(tzinfo=UTC).timestamp()),
                                resource=data.get("resource", RESOURCE), subject=row.actor)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        refusal: str | None = None  # raised after the session block, see the code exchange
        async with get_session() as db:
            row = await db.get(RoomOAuthGrant, grant_hash(refresh_token.token),
                               with_for_update=True)
            if not grant_alive(row) or row.kind != "refresh" or row.client_id != client.client_id:
                refusal = "invalid_grant"
            else:
                stored = json.loads(row.data_json)
                original = stored["scopes"]
                requested = scopes or original
                resource = stored.get("resource", RESOURCE)
                if not set(requested).issubset(set(original)):
                    refusal = "invalid_scope"
                elif not _issuable(client.client_id, row.actor, resource):
                    refusal = "invalid_grant"
            if refusal is None:
                # Rotate both tokens. A Hub seat stays bound to this consent across refreshes.
                await db.execute(delete(RoomOAuthGrant).where(
                    RoomOAuthGrant.family_id == row.family_id))
                await db.flush()
                family = row.family_id if resource == RESOURCES[HUB] else None
                token = await self._issue(db, client.client_id, row.actor, requested,
                                          resource, row.source_kind, family_id=family)
        if refusal:
            raise TokenError(refusal)
        await purge_expired_grants()
        return token

    async def load_access_token(self, token: str) -> RoomAccessToken | None:
        """SDK lookup including revocation. Each resource enforces its own audience."""
        # Existing room-only keys remain valid while clients migrate.
        legacy_actor = match_token(token, load_room_tokens())
        if legacy_actor:
            return RoomAccessToken(token=token, client_id="legacy-room", scopes=SCOPES,
                                   resource=RESOURCE, subject=legacy_actor,
                                   source_kind=static_source_kind(legacy_actor))
        grant = await self.load_realm_token(token, ROOM)
        # The SDK also calls this loader for RFC 7009 access-token revocation.
        if grant is None:
            grant = await self.load_realm_token(token, HUB)
        if grant is None and duet.pinned_client():
            return await self.load_telegram_token(token)
        return grant

    async def load_telegram_token(self, token: str) -> RoomAccessToken | None:
        async with get_session() as db:
            grant = await current_grant(db, token)
        if grant is None:
            return None
        return RoomAccessToken(token=token, client_id=grant.client_id, scopes=list(grant.scopes),
                           expires_at=int(grant.expires.timestamp()),
                           resource=duet.RESOURCE, subject=duet.ACTOR, source_kind=AGENT)

    async def load_memory_token(self, token: str) -> RoomAccessToken | None:
        return await self.load_realm_token(token, MEMORY)

    async def load_realm_token(self, token: str, realm: str) -> RoomAccessToken | None:
        async with get_session() as db:
            row = await db.get(RoomOAuthGrant, grant_hash(token))
            if not grant_alive(row) or row.kind != "access":
                return None
            data = json.loads(row.data_json)
            resource = data.get("resource", RESOURCE)
            if (realm_of_resource(resource) != realm or row.actor not in actors_for(realm)
                    or not duet.client_for_realm(realm, row.client_id)):
                return None
            return RoomAccessToken(
                token=token, client_id=row.client_id, scopes=data["scopes"],
                expires_at=int(row.expires_at.replace(tzinfo=UTC).timestamp()),
                resource=resource, subject=row.actor, source_kind=row.source_kind)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        async with get_session() as db:
            row = await db.get(RoomOAuthGrant, grant_hash(token.token))
            if row and row.family_id:
                await db.execute(delete(RoomOAuthGrant).where(
                    RoomOAuthGrant.family_id == row.family_id))
                log.info("room OAuth grant revoked: client=%r actor=%r",
                         row.client_id, row.actor)

    async def _issue(self, db, client_id: str, actor: str, scopes: list[str],
                     resource: str | None, source_kind: str, family_id: str | None = None) -> OAuthToken:
        # Callers check `_issuable` first and refuse outside the session block.
        realm = realm_of_resource(resource)
        # Expired rows are purged by the caller after commit (purge_expired_grants).
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        family = family_id or uuid.uuid4().hex
        for token, kind, ttl in ((access, "access", ACCESS_SECONDS),
                                 (refresh, "refresh", REFRESH_SECONDS)):
            db.add(RoomOAuthGrant(token_hash=grant_hash(token), kind=kind,
                                  client_id=client_id, actor=actor,
                                  data_json=json.dumps({"scopes": scopes,
                                                        "resource": RESOURCES[realm]}),
                                  expires_at=expiry_after(ttl), family_id=family,
                                  source_kind=source_kind))
        log.info("OAuth grant issued: realm=%s client=%r actor=%r scopes=%s",
                 realm, client_id, actor, " ".join(scopes))
        return OAuthToken(access_token=access, expires_in=ACCESS_SECONDS,
                          refresh_token=refresh, scope=" ".join(scopes))
