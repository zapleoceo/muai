"""Пульт, этап 6: подбор читает реестр один раз за проход и только живых.

1. Результат подбора (reason, ranked, rule_version) тот же, что при чтении всего реестра.
2. proven_results — те же проекты, что прежняя проверка binding_holds по каждой строке.
3. Реестр читается один раз на проход; следующая карточка добавляет один запрос.
4. Ушедший или занятый посреди прохода исполнитель не получает следующую карточку.
Всё синтетика на SQLite."""
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event, update
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office.dispatch import shadow
from vera_shared.office.dispatch.shadow import decide_bounded, pass_snapshot
from vera_shared.office.pick import directory as pick_directory
from vera_shared.office.pick.directory import PgPickDirectory
from vera_shared.office.pick.router import PickRouter
from vera_shared.office.ports.router import RouteContext
from vera_shared.office.registry import access_repo, registry_repo
from vera_shared.office.registry.access_probes import binding_of
from vera_shared.office.registry.access_truth import binding_holds
from vera_shared.office.registry.access_workspaces_service import revoke_workspace
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.routing.policy import RoutingRule

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import grant, prove_access, workspace  # noqa: E402

pytestmark = pytest.mark.asyncio

RULE = RoutingRule("default", 1, ("opus",))


class Rules:
    async def rules(self, task_type):
        return (RULE,)


async def _executor(s, executor_id: str, *, ready: datetime | None, machine: str = "acer",
                    status: str = "ready", stale_epoch: bool = False) -> None:
    s.add(RoomLeaseInstanceRow(instance_id=executor_id, principal="claude",
                               epoch=2 if stale_epoch else 1, secret_sha256="0" * 64))
    await s.flush()
    s.add(OfficeExecutorRow(executor_id=executor_id, principal="claude", runtime="claude-code",
                            machine=machine, status=status, epoch=1, ready_until=ready,
                            max_parallel=2))


async def _registry(db, *, alive: int, old: int, dead_with_proof: int = 0) -> None:
    """alive живых и dead_with_proof мёртвых с доступом на машине acer; old — мёртвый хвост:
    истёкшая готовность на чужой машине, отключённые и записи прошлой эпохи."""
    now = datetime.now(UTC).replace(tzinfo=None)
    await grant()
    await workspace()
    async with db() as s:
        for i in range(alive):
            await _executor(s, f"li_a{i:03}", ready=now + timedelta(minutes=5))
        for i in range(dead_with_proof):
            await _executor(s, f"li_d{i:03}", ready=now - timedelta(minutes=5))
        for i in range(old):
            kind = i % 3
            await _executor(s, f"li_o{i:04}", ready=now - timedelta(days=30) if kind else None,
                            machine="other" if kind == 0 else "acer",
                            status="disabled" if kind == 1 else "offline",
                            stale_epoch=kind == 2)
    await prove_access(db)


async def _whole_registry(s, room, at):
    return await registry_repo.current_executors(s)


async def _both(monkeypatch, project: str, now: datetime):
    router = PickRouter(room="main", rules=Rules(), directory=PgPickDirectory("main"))
    new = await router.choose(project, now)
    with monkeypatch.context() as m:
        m.setattr(registry_repo, "pick_executors", _whole_registry)
        old = await router.choose(project, now)
    return old, new


@pytest.mark.parametrize(("alive", "dead_with_proof"), [(3, 0), (0, 2), (2, 2), (0, 0)])
async def test_live_only_registry_gives_the_same_pick(sqlite_db, monkeypatch, alive,
                                                      dead_with_proof):
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:opus")
    await _registry(sqlite_db, alive=alive, old=30, dead_with_proof=dead_with_proof)
    now = datetime.now(UTC)
    for project in ("Vera", "SIM"):
        for at in (now, now + timedelta(minutes=10)):
            old, new = await _both(monkeypatch, project, at)
            assert (new.reason, new.ranked, new.rule_version) == (
                old.reason, old.ranked, old.rule_version)
    old, new = await _both(monkeypatch, "Vera", now)
    expected = ("picked" if alive else "none_free" if dead_with_proof else "no_access")
    assert new.reason == expected


async def test_live_only_registry_skips_the_dead_tail(sqlite_db):
    await _registry(sqlite_db, alive=2, old=30, dead_with_proof=1)
    async with sqlite_db() as s:
        at = datetime.now(UTC).replace(tzinfo=None)
        ids = [r.executor_id for r in await registry_repo.pick_executors(s, "main", at)]
        everyone = await registry_repo.current_executors(s)
    assert ids == ["li_a000", "li_a001", "li_d000"]
    assert len(everyone) > len(ids)  # мёртвый хвост current_executors читал целиком


async def _old_way(s, room: str, at: datetime) -> list[tuple[str, int, str]]:
    return sorted([(r.instance_id, r.epoch, r.project_key)
                   for r in await access_repo.live_results(s, room, at)
                   if await binding_holds(s, binding_of(r))])


async def test_one_query_binding_check_matches_binding_holds(sqlite_db):
    await _registry(sqlite_db, alive=4, old=9, dead_with_proof=1)
    at = datetime.now(UTC).replace(tzinfo=None)

    async def same() -> list[tuple[str, int, str]]:
        async with sqlite_db() as s:
            new = list(await access_repo.proven_results(s, "main", at))
            assert new == await _old_way(s, "main", at)
        return new

    assert len(await same()) == 5
    async with sqlite_db() as s:  # машина сменилась, исполнитель отключён, эпоха ушла вперёд
        await s.execute(update(OfficeExecutorRow).where(
            OfficeExecutorRow.executor_id == "li_a000").values(machine="moved"))
        await s.execute(update(OfficeExecutorRow).where(
            OfficeExecutorRow.executor_id == "li_a001").values(status="disabled"))
        await s.execute(update(RoomLeaseInstanceRow).where(
            RoomLeaseInstanceRow.instance_id == "li_a002").values(epoch=5))
    assert [r[0] for r in await same()] == ["li_a003", "li_d000"]
    await grant()  # новая версия допуска гасит все прежние результаты
    assert await same() == []
    await prove_access(sqlite_db)
    assert len(await same()) == 2
    assert await revoke_workspace("ws-acer", by="dima", reason="тест")
    assert await same() == []


def _count(engine) -> list[str]:
    seen: list[str] = []
    event.listen(engine.sync_engine, "before_cursor_execute", lambda *a: seen.append(a[2]))
    return seen


async def _cards(router: PickRouter, cards: int) -> list[tuple[str, ...]]:
    now, out = datetime.now(UTC), []
    with pass_snapshot(router):
        for i in range(cards):
            outcome = await decide_bounded(
                router, RouteContext("main", f"t{i}", "Vera", "default", 1), now)
            out.append(outcome.executor_ids)
    return out


async def test_registry_is_read_once_and_each_next_card_adds_one_query(sqlite_db, monkeypatch):
    from vera_shared.db.engine import get_engine

    # первый ответ на SQLite может не уложиться в 0,5 с, и повтор исказил бы счёт
    monkeypatch.setattr(shadow, "ROUTER_TIMEOUT_S", 30.0)
    monkeypatch.setattr(pick_directory, "SNAPSHOT_MAX_AGE", timedelta(minutes=5))
    await _registry(sqlite_db, alive=5, old=30)
    router = PickRouter(room="main", rules=Rules(), directory=PgPickDirectory("main"))
    seen = _count(get_engine())
    await _cards(router, 1)
    few = len(seen)  # 5 исполнителей, 1 карточка
    async with sqlite_db() as s:
        now = datetime.now(UTC).replace(tzinfo=None)
        for i in range(5, 50):
            await _executor(s, f"li_a{i:03}", ready=now + timedelta(minutes=5))
        for i in range(30, 300):
            await _executor(s, f"li_o{i:04}", ready=now - timedelta(days=30), machine="other")
    await prove_access(sqlite_db)
    seen.clear()
    one = await _cards(router, 1)
    per_one = len(seen)  # 50 исполнителей, 1 карточка
    seen.clear()
    twenty = await _cards(router, 20)
    per_twenty = len(seen)  # 50 исполнителей, 20 карточек
    # исполнители, аренды, порог остатка, доказанный доступ — один раз; дальше запрос состояния на карточку
    assert per_one == few == 4
    assert per_twenty == per_one + 19
    assert twenty == one * 20 and len(one[0]) == 50
    seen.clear()  # «до»: без снимка на проход каждая карточка читает реестр заново
    now = datetime.now(UTC)
    for i in range(20):
        await router.decide(RouteContext("main", f"t{i}", "Vera", "default", 1), now)
    assert len(seen) == 20 * per_one


async def test_snapshot_is_reread_when_too_old_or_outside_a_pass(sqlite_db):
    from vera_shared.db.engine import get_engine

    await _registry(sqlite_db, alive=1, old=0)
    directory = PgPickDirectory("main")
    seen, now = _count(get_engine()), datetime.now(UTC)
    with directory.pass_scope():
        first = await directory.candidates(now)
        per_read = len(seen)
        assert await directory.candidates(now + timedelta(seconds=1)) == first
        assert len(seen) == per_read + 1
        await directory.candidates(now + pick_directory.SNAPSHOT_MAX_AGE + timedelta(seconds=2))
        assert len(seen) == 2 * per_read + 1
    await directory.candidates(now)
    assert len(seen) == 3 * per_read + 1


async def test_proven_keeps_its_contract(sqlite_db):
    await _registry(sqlite_db, alive=1, old=3)
    now = datetime.now(UTC)
    access = PgProjectAccess("main")
    assert await access.proven({"li_a000": 1}, now) == {"li_a000": frozenset({"muai"})}
    assert await access.proven({"li_a000": 2}, now) == {}
    assert await access.proven({}, now) == {}
