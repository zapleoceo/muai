"""One read-only Google grant bound to one configured property."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from vera_shared.hub.names import HubNameError

GOOGLE_ISSUER = "https://accounts.google.com"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"  # noqa: S105 - public endpoint


@dataclass(frozen=True)
class GoogleReadonly:
    title: str
    scope: str
    url_key: str
    check_url: Callable[[str], str]
    probe: str
    confirms: Callable[[str, dict[str, Any]], bool]

    def accepts(self, grant: dict[str, Any]) -> bool:
        """Use only a durable, read-only Google grant for a valid property."""
        if not isinstance(grant, dict) or grant.get("issuer") != GOOGLE_ISSUER \
                or grant.get("token_endpoint") != GOOGLE_TOKEN or grant.get("resource") != "":
            return False
        scope, client, url = grant.get("scope"), grant.get("client"), grant.get(self.url_key)
        if not isinstance(scope, str) or scope.split() != [self.scope] or not isinstance(url, str) \
                or not isinstance(client, dict) or client.get("method") != "client_secret_post":
            return False
        try:
            self.check_url(url)
        except HubNameError:
            return False
        credentials = client.get("id"), client.get("secret"), grant.get("access"), grant.get("refresh")
        timestamps = grant.get("issued_at"), grant.get("renew_at")
        return all(isinstance(value, str) and value.strip() for value in credentials) and all(
            type(value) is int and value >= 0 for value in timestamps
        )

    def accepts_for(self, grant: dict[str, Any], url: str) -> bool:
        return self.accepts(grant) and grant[self.url_key] == url
