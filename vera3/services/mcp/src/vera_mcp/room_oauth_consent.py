"""Room OAuth consent steps called by the dashboard over the internal endpoint."""
from __future__ import annotations

import json
import logging
import os
import secrets
from urllib.parse import urlencode

from mcp.server.auth.provider import AuthorizationParams, OAuthClientInformationFull
from vera_shared import telegram_duet as duet
from vera_shared.crypto import decrypt
from vera_shared.db.engine import get_session
from vera_shared.room.source_kind import AGENT, SOURCE_KINDS, check_source_kind

from vera_mcp.oauth_models import RoomOAuthClient, RoomOAuthGrant
from vera_mcp.oauth_realms import actors_for, realm_of_resource
from vera_mcp.room_oauth_config import CODE_SECONDS, SCOPES
from vera_mcp.room_oauth_grant import expiry_after, grant_alive, grant_hash

log = logging.getLogger("vera_mcp.room_oauth")


class RoomOAuthConsentMixin:
    async def pending_details(self, ticket: str) -> dict | None:
        """Internal dashboard call only; returns display metadata, never secrets."""
        async with get_session() as db:
            row = await db.get(RoomOAuthGrant, grant_hash(ticket)) if ticket else None
            if not grant_alive(row) or row.kind != "pending":
                return None
            client = await db.get(RoomOAuthClient, row.client_id)
            if client is None:
                return None
            info = OAuthClientInformationFull.model_validate_json(
                decrypt(client.encrypted_info, secret=os.environ["ROOM_OAUTH_KEY"]))
            params = AuthorizationParams.model_validate_json(row.data_json)
            realm = realm_of_resource(params.resource)
            return {"client_id": row.client_id, "client_name": info.client_name,
                    "redirect_uri": str(params.redirect_uri),
                    "scopes": params.scopes or SCOPES, "realm": realm,
                    "actors": sorted(actors_for(realm)) if realm else [],
                    "source_kinds": list(SOURCE_KINDS)}

    async def approve_pending(self, ticket: str, actor: str, source_kind: str = AGENT, *,
                              allow_telegram_send: bool = False,
                              allow_telegram_direct: bool = False,
                              allow_telegram_rules: bool = False) -> str | None:
        """Internal dashboard call only; consumes a ticket once and returns redirect."""
        check_source_kind(source_kind)
        async with get_session() as db:
            row = await db.get(RoomOAuthGrant, grant_hash(ticket), with_for_update=True)
            if not grant_alive(row) or row.kind != "pending":
                return None
            params = AuthorizationParams.model_validate_json(row.data_json)
            realm = realm_of_resource(params.resource)
            if (realm is None or actor not in actors_for(realm)
                    or not duet.client_for_realm(realm, row.client_id)):
                return None
            # Telegram tokens never write room events, so the role is fixed, not chosen.
            if realm == duet.TELEGRAM and source_kind != AGENT:
                raise ValueError("telegram grants are always source_kind=agent")
            scopes = params.scopes or SCOPES
            if realm == duet.TELEGRAM:
                withheld = {duet.SEND} if not allow_telegram_send else set()
                if not allow_telegram_direct:
                    withheld.add(duet.DIRECT)
                if not allow_telegram_rules:
                    withheld.add(duet.RULES)
                scopes = [s for s in scopes if s not in withheld]
                if not scopes:
                    return None
            code = secrets.token_urlsafe(32)
            code_data = {
                "scopes": scopes,
                "expires_at": expiry_after(CODE_SECONDS).timestamp(),
                "client_id": row.client_id,
                "code_challenge": params.code_challenge,
                "redirect_uri": str(params.redirect_uri),
                "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                "resource": params.resource, "subject": actor,
            }
            db.add(RoomOAuthGrant(token_hash=grant_hash(code), kind="code",
                                  client_id=row.client_id, actor=actor,
                                  source_kind=source_kind, data_json=json.dumps(code_data),
                                  expires_at=expiry_after(CODE_SECONDS)))
            await db.delete(row)
            log.info("OAuth consent approved: realm=%s client=%r actor=%r source_kind=%s",
                     realm, row.client_id, actor, source_kind)
        query = {"code": code}
        if params.state:
            query["state"] = params.state
        sep = "&" if params.redirect_uri.query else "?"
        return f"{params.redirect_uri}{sep}{urlencode(query)}"
