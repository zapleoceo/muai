"""The fixed Google Analytics Data API route for the explicitly selected GA4 property."""
from __future__ import annotations

import re
from typing import Any

from vera_shared.hub.google_grant import GoogleReadonly
from vera_shared.hub.names import HubNameError

DATA_URL = "https://analyticsdata.googleapis.com/v1beta"
GOOGLE_ANALYTICS_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
_PROPERTY = re.compile(re.escape(DATA_URL) + r"/properties/[1-9][0-9]{0,19}")


def analytics_url(value: str) -> str:
    if not _PROPERTY.fullmatch(value):
        raise HubNameError("Google Analytics needs a specific GA4 property URL")
    return value


def _confirms(url: str, body: dict[str, Any]) -> bool:
    return body.get("name") == f"{url.removeprefix(DATA_URL + '/')}/metadata"


ANALYTICS_ACCESS = GoogleReadonly("Google Analytics", GOOGLE_ANALYTICS_SCOPE, "analytics_url", analytics_url,
                                  "/metadata", _confirms)
