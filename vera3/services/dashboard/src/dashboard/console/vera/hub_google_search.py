"""Browser consent for the registered, read-only Search Console client."""
from __future__ import annotations

import os
from typing import Any
from urllib.parse import unquote, urlencode

import httpx
from vera_shared.hub import upstream_oauth as oauth
from vera_shared.hub.names import HubNameError
from vera_shared.hub.search_console import (
    GOOGLE_SEARCH_ISSUER,
    GOOGLE_SEARCH_SCOPE,
    GOOGLE_SEARCH_TOKEN,
    SITES_URL,
    property_url,
    validate_google_search_grant,
)

_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
_READERS = {"siteOwner", "siteFullUser", "siteRestrictedUser"}


def registration(url: str, redirect_uri: str) -> tuple[oauth.AuthServer, dict[str, Any]]:
    try:
        property_url(url)
    except HubNameError as error:
        raise oauth.OAuthError("search_console_property") from error
    client_id = os.getenv("GSC_OAUTH_CLIENT_ID", "").strip()
    secret = os.getenv("GSC_OAUTH_CLIENT_SECRET", "").strip()
    if not client_id or not secret:
        raise oauth.OAuthError("search_console_client")
    server = oauth.AuthServer(GOOGLE_SEARCH_ISSUER, _AUTHORIZE, GOOGLE_SEARCH_TOKEN, "",
                              "client_secret_post", (GOOGLE_SEARCH_SCOPE,))
    client = {"id": client_id, "secret": secret, "method": server.auth_method, "issuer": server.issuer,
              "redirect_uri": redirect_uri, "expires_at": 0}
    return server, client


def authorize_url(url: str) -> str:
    return url + "&" + urlencode({"access_type": "offline", "include_granted_scopes": "false",
                                  "prompt": "select_account consent"})


async def verify_property(http: httpx.AsyncClient, url: str, grant: dict[str, Any]) -> None:
    """Validate the same property and scope that the runtime connector will use."""
    if not validate_google_search_grant(grant):
        raise oauth.OAuthError("search_console_grant")
    try:
        url = property_url(url)
        reply = await http.get(url, headers={"Authorization": f"Bearer {grant['access']}"},
                               timeout=oauth.TIMEOUT_S, follow_redirects=False)
        if reply.status_code in (401, 403, 404):
            raise oauth.OAuthError("search_console_property")
        if reply.status_code != 200:
            raise oauth.OAuthError("unavailable")
        body = reply.json()
    except (httpx.HTTPError, ValueError) as error:
        raise oauth.OAuthError("unavailable") from error
    if not isinstance(body, dict):
        raise oauth.OAuthError("search_console_property")
    level = body.get("permissionLevel")
    if (not isinstance(level, str) or level not in _READERS
            or body.get("siteUrl") != unquote(url.removeprefix(SITES_URL + "/"))):
        raise oauth.OAuthError("search_console_property")
