"""Display filters for the owner's board and inbox. Never used to grant access or dispatch work."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import and_, func, true


def _key(value: str | None) -> str:
    return (value or "").strip().lower() or "-"


@dataclass(frozen=True)
class DisplayScope:
    area: str
    project: str
    areas: dict[str, str]
    groups: dict[str, str]

    def matches(self, name: str | None, *, work: bool = False) -> bool:
        key = _key(name)
        group = self.groups.get(key, key)
        kind = self.areas.get(key, "work" if work else "personal")
        return (not self.project or group == self.project) and (not self.area or kind == self.area)

    def predicate(self, column, *, include_unknown: bool = False):
        key = func.coalesce(func.nullif(func.lower(func.trim(column)), ""), "-")
        filters = [true()]
        if self.project:
            aliases = {key for key, value in self.groups.items() if value == self.project}
            filters.append(key.in_(sorted(aliases | {self.project})))
        if self.area:
            work = key.in_([name for name, value in self.areas.items() if value == "work"])
            if self.area == "work" and include_unknown:
                work = work | key.not_in(list(self.areas))
            filters.append(work if self.area == "work" else ~work)
        return and_(*filters)


async def display_scope(area: str = "", project: str = "") -> DisplayScope:
    if not (area or project):
        return DisplayScope("", "", {}, {})
    from dashboard.console.projects import project_index

    areas, groups = await project_index()
    key = _key(project) if project else ""
    return DisplayScope(area, groups.get(key, key), areas, groups)
