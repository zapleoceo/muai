"""Кандидаты agents.pick из реестра: исполнители текущей эпохи, живые аренды и проекты с
доказанным доступом (PgProjectAccess, office_access_results). Заявка клиента из office_hello
в снимок не попадает: неизвестный доступ = исполнитель просто не получает предложение.

Из реестра читаются только живые записи (registry_repo.pick_executors): мёртвый хвост
старых экземпляров на подбор не влияет. Внутри pass_scope() снимок читается один раз на
проход диспетчера, а не на каждую карточку и раунд; старше SNAPSHOT_MAX_AGE он
перечитывается. Офер ничего не выдаёт: accept заново проверяет доступ под блокировкой."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.office.pick.rank import PickCandidate
from vera_shared.office.ports.executor_directory import ProvenProjects
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.registry.rows import naive_at
from vera_shared.office.registry.tiers import tier_of
from vera_shared.office.routing.project_key import project_key_or_none

#: меньше окна раунда (5 с): снимок не переживает раунд, в котором его прочли
SNAPSHOT_MAX_AGE = timedelta(seconds=4)

# Изменяемый держатель, а не значение: decide_bounded зовёт Router в отдельной задаче
# asyncio (копия контекста), и снимок, прочитанный там, должен достаться следующей карточке.
_pass: ContextVar[dict[str, object] | None] = ContextVar("pick_directory_pass", default=None)


class PgPickDirectory:
    def __init__(self, room: str, access: ProvenProjects | None = None) -> None:
        self._room = room
        self._access = access or PgProjectAccess(room)

    @contextmanager
    def pass_scope(self) -> Iterator[None]:
        """Один снимок реестра на проход диспетчера (live_pass, retry_pass)."""
        token = _pass.set({})
        try:
            yield
        finally:
            _pass.reset(token)

    async def candidates(self, now: datetime) -> tuple[PickCandidate, ...]:
        held = _pass.get()
        if held is not None and held.get("owner") is self:
            taken = held["at"]
            assert isinstance(taken, datetime)
            if taken <= now <= taken + SNAPSHOT_MAX_AGE:
                return held["items"]  # type: ignore[return-value]
        items = await self._read(now)
        if held is not None:
            held.update(owner=self, at=now, items=items)
        return items

    async def _read(self, now: datetime) -> tuple[PickCandidate, ...]:
        at = naive_at(now)
        async with get_session() as s:
            rows = await repo.pick_executors(s, self._room, at)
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
