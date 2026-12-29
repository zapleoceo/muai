"""Public instructions for a delivered task, with optional Room-only routing contacts."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.pm_estimates import has_pm_ref, pm_rows, shown_estimate
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.project_key import project_key_or_none

_LOG = logging.getLogger(__name__)
_GUIDE = "https://github.com/zapleoceo/muai/blob/master/vera3/docs/office-access-library.md"
_SECTIONS = {
    "muai": "muai", "vera": "muai", "vera3": "muai",
    "aibroker": "aibroker", "aib": "aibroker", "sim": "sim",
    "office": "office", "panel": "office", "my.zapleo.com": "office",
    "veranda": "veranda", "cloudflare": "cloudflare",
    "mail": "connectors", "gmail": "connectors", "connectors": "connectors",
}
_REQUEST = ("В этой карточке укажите проект, роль, операцию, среду и срок. "
            "Попросите координатора передать запрос владельцу ресурса. "
            "Не передавайте секреты. Справочник не выдаёт прав.")


def access_guide(project: str | None) -> dict[str, str]:
    """An allowlisted public link, usable without a dashboard session."""
    section = _SECTIONS.get(project_key_or_none(project) or "", "запрос-доступа")
    return {"url": f"{_GUIDE}#{section}", "request": _REQUEST}


async def assignment_view(task: dict[str, Any] | None, recipient: str) -> dict[str, Any] | None:
    """Enrich only the successful recipient's response, never stored task data or refs."""
    if task is None or task["lease_holder"] != recipient:
        return task
    project = project_key_or_none(task["project"])
    guide: dict[str, Any] = access_guide(project)
    if task["room"] == "main" and project and project in _SECTIONS:
        # Document anchors may have aliases. A grant covers one project (access_key), never another.
        try:
            async with asyncio.timeout(1), get_session() as session:
                row = await policy_repo.current_grant(session, task["room"], project)
                principals = policy_repo.principals_of(row)
        except (TimeoutError, SQLAlchemyError):
            # The lease is already committed. Do not lose its receipt on a failed lookup.
            _LOG.warning("Office routing contacts unavailable")
        else:
            if recipient in principals:
                # No arbitrary account labels, workspace names or grant metadata leave Room.
                contacts = [role for key, role in (("dot", "Dot"), ("claude", "Claude"))
                            if key in principals]
                if contacts:
                    guide["office_routing_contacts"] = contacts
    extra = {}
    task_id, fence = task.get("task_id"), task.get("fencing_token")
    if isinstance(task_id, str) and fence is not None and has_pm_ref(task_id, task.get("refs") or []):
        key = task["room"], task_id
        try:
            async with asyncio.timeout(1), get_session() as session:
                current = await session.get(RoomTaskRow, key)
                if current and current.lease_holder == recipient and current.fencing_token == fence:
                    prepared = (await pm_rows(session, [current])).get(key, {})
                    if preliminary := shown_estimate(prepared):
                        extra["pm_work_estimate"] = preliminary
        except (TimeoutError, SQLAlchemyError):
            _LOG.warning("Office preliminary estimate unavailable")
    return {**task, "access_guide": guide, **extra}
