"""Запись допусков проектов: только новой версией, с автором и причиной. Пульт — SOL C;
до него — владелец через grants_cli."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from vera_shared.db.engine import get_session
from vera_shared.office.routing import policy_repo
from vera_shared.room.task_fields import PROJECT_RE

ROOM_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
PRINCIPAL_RE = re.compile(r"^[a-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class GrantVersion:
    version: int
    principals: tuple[str, ...]
    changed_by: str
    reason: str
    created_at: datetime


def _validate(room: str, project: str, principals: list[str], changed_by: str,
              reason: str) -> list[str]:
    if not ROOM_RE.match(room):
        raise ValueError(f"bad room {room!r}")
    if not PROJECT_RE.match(project.strip()):
        raise ValueError(f"bad project {project!r}")
    bad = [p for p in principals if not PRINCIPAL_RE.match(p)]
    if bad:
        raise ValueError(f"bad principal names: {', '.join(map(repr, bad))}")
    if not changed_by.strip() or len(changed_by) > 64:
        raise ValueError("changed_by must name who changes the grant")
    if not reason.strip():
        raise ValueError("a reason is required for every grant change")
    return sorted(set(principals))


async def set_project_grants(*, room: str, project: str, principals: list[str],
                             changed_by: str, reason: str) -> int:
    """Пустой список — явное «никому» новой версией, прежние версии остаются журналом."""
    clean = _validate(room, project, principals, changed_by, reason)
    async with get_session() as s:
        version = await policy_repo.append_grant(
            s, room=room, project=project, principals=clean,
            changed_by=changed_by.strip(), reason=reason.strip())
        await s.commit()
    return version


async def project_grant_history(room: str, project: str) -> list[GrantVersion]:
    async with get_session() as s:
        rows = await policy_repo.grant_history(s, room, project)
    return [GrantVersion(r.version, tuple(sorted(policy_repo.principals_of(r))),
                         r.changed_by, r.reason, r.created_at) for r in rows]
