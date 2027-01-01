"""Hub connectors that use a separate read-only Google sign-in."""
from __future__ import annotations

from typing import Any

from vera_shared.hub.google_analytics import ANALYTICS_ACCESS
from vera_shared.hub.google_grant import GoogleReadonly
from vera_shared.hub.names import ANALYTICS, SEARCH_CONSOLE
from vera_shared.hub.search_console import SEARCH_ACCESS

GOOGLE_READONLY: dict[str, GoogleReadonly] = {SEARCH_CONSOLE: SEARCH_ACCESS, ANALYTICS: ANALYTICS_ACCESS}


def google_access(project: str, slug: str) -> GoogleReadonly | None:
    return GOOGLE_READONLY.get(f"{project}/{slug}")


def grant_fits(access: GoogleReadonly | None, grant: dict[str, Any], url: str) -> bool:
    """A Google grant serves only its own connector; other connectors never hold one."""
    if access is None:
        return not any(known.url_key in grant for known in GOOGLE_READONLY.values())
    return access.accepts_for(grant, url)
