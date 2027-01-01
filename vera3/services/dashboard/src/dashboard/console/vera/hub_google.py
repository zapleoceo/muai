"""Browser consent for the registered, read-only Google connectors."""
from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlencode

import httpx
from vera_shared.hub import upstream_oauth as oauth
from vera_shared.hub.google_grant import GOOGLE_ISSUER, GOOGLE_TOKEN, GoogleReadonly
from vera_shared.hub.names import HubNameError

_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"


def registration(google: GoogleReadonly, url: str, redirect_uri: str) -> tuple[oauth.AuthServer, dict[str, Any]]:
    try:
        google.check_url(url)
    except HubNameError as error:
        raise oauth.OAuthError("google_property") from error
    client_id = os.getenv("GSC_OAUTH_CLIENT_ID", "").strip()
    secret = os.getenv("GSC_OAUTH_CLIENT_SECRET", "").strip()
    if not client_id or not secret:
        raise oauth.OAuthError("google_client")
    server = oauth.AuthServer(GOOGLE_ISSUER, _AUTHORIZE, GOOGLE_TOKEN, "", "client_secret_post", (google.scope,))
    client = {"id": client_id, "secret": secret, "method": server.auth_method, "issuer": server.issuer,
              "redirect_uri": redirect_uri, "expires_at": 0}
    return server, client


def authorize_url(url: str) -> str:
    return url + "&" + urlencode({"access_type": "offline", "include_granted_scopes": "false",
                                  "prompt": "select_account consent"})


async def verify_property(http: httpx.AsyncClient, google: GoogleReadonly, url: str, grant: dict[str, Any]) -> None:
    """Validate the same property and scope that the runtime connector will use."""
    if not google.accepts_for(grant, url):
        raise oauth.OAuthError("google_grant")
    try:
        reply = await http.get(url + google.probe, headers={"Authorization": f"Bearer {grant['access']}"},
                               timeout=oauth.TIMEOUT_S, follow_redirects=False)
        if reply.status_code in (401, 403, 404):
            raise oauth.OAuthError("google_property")
        if reply.status_code != 200:
            raise oauth.OAuthError("unavailable")
        body = reply.json()
    except (httpx.HTTPError, ValueError) as error:
        raise oauth.OAuthError("unavailable") from error
    if not isinstance(body, dict) or not google.confirms(url, body):
        raise oauth.OAuthError("google_property")
