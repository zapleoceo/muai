"""The fixed Google Search Console REST route for the explicitly selected property."""
from __future__ import annotations

from urllib.parse import quote, unquote, urlsplit

from vera_shared.hub.names import HubNameError

SITES_URL = "https://www.googleapis.com/webmasters/v3/sites"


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
