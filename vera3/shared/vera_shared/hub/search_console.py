"""The fixed Google Search Console REST route for the explicitly selected property."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote, unquote, urlsplit

from vera_shared.hub.names import HubNameError

SITES_URL = "https://www.googleapis.com/webmasters/v3/sites"
GOOGLE_SEARCH_ISSUER = "https://accounts.google.com"
GOOGLE_SEARCH_TOKEN = "https://oauth2.googleapis.com/token"  # noqa: S105 - public endpoint
GOOGLE_SEARCH_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"


def validate_google_search_grant(grant: dict[str, Any]) -> bool:
    """Use only a durable, read-only Google grant for the configured property."""
    if not isinstance(grant, dict) or grant.get("issuer") != GOOGLE_SEARCH_ISSUER \
            or grant.get("token_endpoint") != GOOGLE_SEARCH_TOKEN or grant.get("resource") != "":
        return False
    scope, client = grant.get("scope"), grant.get("client")
    if not isinstance(scope, str) or scope.split() != [GOOGLE_SEARCH_SCOPE] \
            or not isinstance(client, dict) or client.get("method") != "client_secret_post":
        return False
    url = grant.get("search_console_url")
    if not isinstance(url, str):
        return False
    try:
        property_url(url)
    except HubNameError:
        return False
    credentials = client.get("id"), client.get("secret"), grant.get("access"), grant.get("refresh")
    timestamps = grant.get("issued_at"), grant.get("renew_at")
    return all(isinstance(value, str) and value.strip() for value in credentials) and all(
        type(value) is int and value >= 0 for value in timestamps
    )


def property_url(value: str) -> str:
    if not value.startswith(SITES_URL + "/"):
        raise HubNameError("Search Console needs a specific Google property URL")
    property_id = unquote(value.removeprefix(SITES_URL + "/"))
    if property_id.startswith("sc-domain:"):
        domain = property_id.removeprefix("sc-domain:")
        valid = domain and all(part and part.replace("-", "").isalnum() for part in domain.split("."))
    else:
        try:
            parts = urlsplit(property_id)
        except ValueError as error:
            raise HubNameError("Invalid Search Console URL-prefix property") from error
        valid = parts.scheme in ("http", "https") and parts.hostname and not (
            parts.username or parts.password or parts.query or parts.fragment
        )
    if not valid or any(char.isspace() for char in property_id) or value != f"{SITES_URL}/{quote(property_id, safe='')}":
        raise HubNameError("Search Console property must be a URL-encoded domain or URL prefix")
    return value
