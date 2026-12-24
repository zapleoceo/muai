"""Кандидаты agents.pick из реестра: исполнители текущей эпохи, живые аренды и проекты с
доказанным доступом (PgProjectAccess, office_access_results). Заявка клиента из office_hello
в снимок не попадает: неизвестный доступ = исполнитель просто не получает предложение."""
from __future__ import annotations

from datetime import datetime

from vera_shared.db.engine import get_session
from vera_shared.office.pick.rank import PickCandidate
from vera_shared.office.ports.executor_directory import ProvenProjects
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.registry.rows import naive_at
from vera_shared.office.registry.tiers import tier_of
from vera_shared.office.routing.project_key import project_key_or_none


class PgPickDirectory:
    def __init__(self, room: str, access: ProvenProjects | None = None) -> None:
        self._access = access or PgProjectAccess(room)

    async def candidates(self, now: datetime) -> tuple[PickCandidate, ...]:
        at = naive_at(now)
        async with get_session() as s:
            rows = await repo.current_executors(s)
            leases = await repo.live_leases(s, [r.executor_id for r in rows], at)
        proven = await self._access.proven({r.executor_id: r.epoch for r in rows}, now)
        out: list[PickCandidate] = []
        for r in rows:
            projects = proven.get(r.executor_id, frozenset())
            out.append(PickCandidate(
                executor_id=r.executor_id, tier=tier_of(r.principal), status=r.status,
                ready_until=r.ready_until, quota_state=r.quota_state, runtime=r.runtime,
                active_leases=leases.get(r.executor_id, 0), max_parallel=r.max_parallel,
                projects=frozenset(filter(None, map(project_key_or_none, projects))),
                limits=tuple(w for w in (r.limits or []) if isinstance(w, dict)),
                paused_until=r.paused_until))
        return tuple(out)
