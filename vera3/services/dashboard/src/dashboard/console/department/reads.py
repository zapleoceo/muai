"""Read-only projections of the console views available to department tools."""
from __future__ import annotations

from pydantic import Field
from vera_shared.db.engine import get_session

from dashboard.console import cf_connect, deps, routes, sites
from dashboard.console.department import listener_repo
from dashboard.console.overview_contracts import ActiveTask
from dashboard.console.studio_team import sources
from dashboard.console.studio_team import state as st
from dashboard.console.studio_team.plans import Form


class SiteQuery(Form):
    host: str = Field(default=sites.DEFAULT_HOST, max_length=253, pattern=r"^[a-z0-9.-]+$")
    days: int = Field(default=7, ge=1, le=30)


class JobQuery(Form):
    job_id: int = Field(ge=1, le=2**63 - 1)


async def _revision() -> str:
    """Read before the data: a fact written in between is then noticed next time, not lost."""
    async with get_session() as s:
        return await listener_repo.office_revision(s)


async def activity() -> st.Row:
    revision = await _revision()
    return {"revision": revision, "items": await sources.activity()}


async def sla(days: int) -> st.Row:
    revision = await _revision()
    view = await routes.get_sla(days)
    return {"revision": revision, **view.model_dump(mode="json")}


def _card(task: ActiveTask) -> st.Row:
    """One line per card: `brief` repeats its room, number and title, only the lease is new."""
    row = task.model_dump(mode="json", exclude={"brief"}, exclude_none=True)
    if task.brief:
        row["lease_until"] = task.brief.model_dump(mode="json")["lease_until"]
    return row


async def executors() -> st.Row:
    revision = await _revision()
    overview = await routes.get_overview()
    # The Office session name is a public display label, not the console session cookie.
    # `online` is the Office presence flag; offline sessions stay only with an open card.
    shown = [item for item in overview.executors if item.online or item.tasks or item.reserved or item.assigned]
    items = [
        {**item.model_dump(mode="json", exclude={"session", "tasks", "assigned", "reserved"}), "session_name": item.session,
         "tasks": [_card(t) for t in item.tasks], "assigned": [_card(t) for t in item.assigned],
         **({"reserved": [_card(t) for t in item.reserved]} if item.reserved else {})}
        for item in shown
    ]
    return {"generated_at": overview.generated_at, "revision": revision, "items": items,
            "hidden_offline": len(overview.executors) - len(shown)}


async def guards() -> st.Row:
    view = await routes.get_guards(deps.guard_store())
    return view.model_dump(mode="json")


async def analytics(host: str, days: int) -> st.Row:
    report = await routes.get_sites(await deps.site_analytics(), host=host, days=days)
    if not report.available:
        return report.model_dump(include={"host", "days", "available", "hint"})
    return report.model_dump(mode="json")


async def cloudflare() -> st.Row:
    status = await cf_connect.status()
    return status.model_dump(mode="json", include={"connected", "verified_at"})


def _project(rows: list[st.Row], fields: tuple[str, ...]) -> list[st.Row]:
    return [{k: row[k] for k in fields} for row in rows]


async def connections() -> st.Row:
    data = await sources.hub()
    return {
        "endpoints": _project(data["endpoints"], (
            "project", "slug", "title", "enabled", "health", "health_at", "tool_count", "transport",
        )),
        "members": _project(data["members"], ("name", "enabled", "allow", "last_seen_at")),
    }


async def hublog() -> list[st.Row]:
    return _project((await sources.hub())["events"], (
        "agent", "method", "tool", "project", "upstream", "status", "duration_ms", "created_at",
    ))
