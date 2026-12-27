"""Display filters for the owner's board and inbox. Never used to grant access or dispatch work."""
from __future__ import annotations

from vera_shared.inbox.display_scope import DisplayScope as DisplayScope
from vera_shared.inbox.display_scope import _key


async def display_scope(area: str = "", project: str = "") -> DisplayScope:
    if not (area or project):
        return DisplayScope("", "", {}, {})
    from dashboard.console.projects import project_index

    areas, groups = await project_index()
    key = _key(project) if project else ""
    return DisplayScope(area, groups.get(key, key), areas, groups)
