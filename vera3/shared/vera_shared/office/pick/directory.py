"""Кандидаты agents.pick из реестра: исполнители текущей эпохи, живые аренды и проекты с
доказанным доступом (PgProjectAccess, office_access_results). Заявка клиента из office_hello
в снимок не попадает: неизвестный доступ = исполнитель просто не получает предложение.

Из реестра читаются только живые записи (registry_repo.pick_executors): мёртвый хвост
старых экземпляров на подбор не влияет. Внутри pass_scope() реестр и доказанный доступ
читаются один раз на проход диспетчера, а готовность, паузы, квота и аренды кандидатов
перечитываются одним запросом перед каждой карточкой: предыдущая могла занять исполнителя.
Снимок старше SNAPSHOT_MAX_AGE читается заново. Доступ под блокировкой проверяет accept."""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.pick import reserve
from vera_shared.office.pick.rank import PickCandidate
from vera_shared.office.ports.executor_directory import ProvenProjects
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.registry.rows import naive_at
from vera_shared.office.registry.tiers import tier_of
from vera_shared.office.routing.project_key import access_key_or_none

#: меньше окна раунда (5 с): снимок не переживает раунд, в котором его прочли
SNAPSHOT_MAX_AGE = timedelta(seconds=4)


@dataclass(frozen=True)
class _Snapshot:
    """Кто в этом проходе кандидат: эпоха исполнителя и проекты с доказанным в ней доступом."""
    at: datetime
    epochs: Mapping[str, int]
    proven: Mapping[str, frozenset[str]]
    reserve: float


# Изменяемый держатель, а не значение: decide_bounded зовёт Router в отдельной задаче
# asyncio (копия контекста), и снимок, прочитанный там, должен достаться следующей карточке.
_pass: ContextVar[dict[PgPickDirectory, _Snapshot] | None] = ContextVar(
    "pick_directory_pass", default=None)


class PgPickDirectory:
    def __init__(self, room: str, access: ProvenProjects | None = None) -> None:
        self._room = room
        self._access = access or PgProjectAccess(room)

    @contextmanager
    def pass_scope(self) -> Iterator[None]:
        """Один снимок реестра на проход диспетчера."""
        token = _pass.set({})
        try:
            yield
        finally:
            _pass.reset(token)

    async def candidates(self, now: datetime) -> tuple[PickCandidate, ...]:
        held = _pass.get()
        known = held.get(self) if held is not None else None
        if known is not None and known.at <= now <= known.at + SNAPSHOT_MAX_AGE:
            return await self._refreshed(known, now)
        at = naive_at(now)
        async with get_session() as s:
            rows = await repo.pick_executors(s, self._room, at)
            leases = await repo.live_leases(s, [r.executor_id for r in rows], at)
            percent = (await reserve.current(s)).percent
        epochs = {r.executor_id: r.epoch for r in rows}
        proven = await self._access.proven(epochs, now)
        if held is not None:
            held[self] = _Snapshot(now, epochs, proven, percent)
        return _candidates(((r, leases.get(r.executor_id, 0)) for r in rows), proven, percent)

    async def _refreshed(self, known: _Snapshot, now: datetime) -> tuple[PickCandidate, ...]:
        """Один запрос по кандидатам снимка. Новая эпоха — уже другой экземпляр: доступ снимка не его."""
        async with get_session() as s:
            rows = await repo.executors_with_leases(s, sorted(known.proven), naive_at(now))
        return _candidates(((r, n) for r, n in rows if r.epoch == known.epochs[r.executor_id]),
                           known.proven, known.reserve)


def _candidates(rows: Iterable[tuple[OfficeExecutorRow, int]],
                proven: Mapping[str, frozenset[str]], percent: float) -> tuple[PickCandidate, ...]:
    return tuple(PickCandidate(
        executor_id=r.executor_id, tier=tier_of(r.principal), status=r.status,
        ready_until=r.ready_until, quota_state=r.quota_state, runtime=r.runtime,
        active_leases=leases, max_parallel=r.max_parallel,
        projects=frozenset(filter(None, map(
            access_key_or_none, proven.get(r.executor_id, frozenset())))),
        limits=tuple(w for w in (r.limits or []) if isinstance(w, dict)),
        paused_until=r.paused_until, reserve=percent) for r, leases in rows)
