"""Пробы доступа на таблицах 077: сервер выдаёт пробу из своей правды, отвечает только тот
же экземпляр, каждая причина отказа контракта #154 оставляет снимок PgProjectAccess пустым.
Всё синтетика на SQLite."""
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry.access_contract import AttestationRejected
from vera_shared.office.registry.access_probes import PgAccessProbes, ProbeAnswer
from vera_shared.office.registry.pg_project_access import PgProjectAccess
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.room.lease_check import StaleInstance
from vera_shared.room.lease_instances import register_instance

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import (  # noqa: E402
    PATH,
    REPO,
    answer,
    enrolled,
    grant,
    workspace,
    world,
)

pytestmark = pytest.mark.asyncio


async def _nothing(executor_id: str, epoch: int, now: datetime) -> bool:
    return await PgProjectAccess("main").verified(executor_id, epoch, now) == frozenset()


async def test_the_runners_answer_puts_the_project_into_the_snapshot(sqlite_db) -> None:
    executor_id, handle, probe, now = await world()
    b = probe.challenge.binding
    assert (b.room, b.project_key, b.repo, b.principal, b.workspace_id, b.instance_id,
            b.grant_version) == ("main", "vera", REPO, "claude", "ws-acer", executor_id, 1)
    assert probe.path == PATH
    access = PgProjectAccess("main")
    assert isinstance(access, ProjectAccess)
    assert await _nothing(executor_id, b.epoch, now)
    att = await PgAccessProbes("main").answer("claude", handle, answer(probe), now)
    assert att.expires_at == now + timedelta(minutes=30)
    assert await access.verified(executor_id, b.epoch, now) == {"vera"}
    assert await _nothing(executor_id, b.epoch + 1, now)
    assert await PgProjectAccess("other").verified(executor_id, b.epoch, now) == frozenset()


async def test_the_snapshot_asks_once_for_all_executors(sqlite_db) -> None:
    from sqlalchemy import event
    from vera_shared.db.engine import get_engine

    executor_id, handle, probe, now = await world()
    await PgAccessProbes("main").answer("claude", handle, answer(probe), now)
    access, epoch = PgProjectAccess("main"), probe.challenge.binding.epoch
    seen: list[str] = []
    event.listen(get_engine().sync_engine, "before_cursor_execute",
                 lambda *args: seen.append(args[2]))
    alone = await access.proven({executor_id: epoch}, now)
    single = len(seen)
    crowd = {executor_id: epoch, **{f"li_old{i}": 1 for i in range(200)}}
    assert await access.proven(crowd, now) == alone == {executor_id: frozenset({"vera"})}
    assert len(seen) == 2 * single
    assert await access.proven({executor_id: epoch + 1}, now) == {}
    assert await access.proven({executor_id: epoch}, now + timedelta(hours=1)) == {}
    await grant()
    assert await access.proven(crowd, now) == {}


async def test_a_probe_is_single_use_even_after_a_failed_answer(sqlite_db) -> None:
    executor_id, handle, probe, now = await world()
    access = PgAccessProbes("main")
    with pytest.raises(AttestationRejected, match="ttl_too_long"):
        await access.answer("claude", handle, answer(probe, ttl=timedelta(hours=2)), now)
    for _ in range(2):
        with pytest.raises(AttestationRejected, match="unknown_nonce"):
            await access.answer("claude", handle, answer(probe), now)
    stray = ProbeAnswer("never-issued-nonce-value", probe.challenge.binding,
                        timedelta(minutes=5))
    with pytest.raises(AttestationRejected, match="unknown_nonce"):
        await access.answer("claude", handle, stray, now)
    assert await _nothing(executor_id, probe.challenge.binding.epoch, now)


async def test_an_expired_probe_is_refused_as_expired_and_consumed(sqlite_db) -> None:
    executor_id, handle, probe, now = await world()
    access, late = PgAccessProbes("main"), now + timedelta(seconds=61)
    with pytest.raises(AttestationRejected) as caught:
        await access.answer("claude", handle, answer(probe), late)
    assert caught.value.reason == "expired"
    with pytest.raises(AttestationRejected) as again:
        await access.answer("claude", handle, answer(probe), late)
    assert again.value.reason == "unknown_nonce"
    assert await _nothing(executor_id, probe.challenge.binding.epoch, late)


@pytest.mark.parametrize(("reason", "build", "shift"), [
    ("binding_mismatch", lambda p: answer(p, epoch=99), timedelta(0)),
    ("binding_mismatch", lambda p: answer(p, repo="someone/else"), timedelta(0)),
    ("bad_time", lambda p: answer(p), -timedelta(seconds=1)),
    ("expired", lambda p: answer(p, ttl=timedelta(0)), timedelta(0)),
    ("ttl_too_long", lambda p: answer(p, ttl=timedelta(hours=1, seconds=1)), timedelta(0)),
])
async def test_each_shape_rejection_leaves_no_access(sqlite_db, reason, build, shift) -> None:
    executor_id, handle, probe, now = await world()
    with pytest.raises(AttestationRejected) as caught:
        await PgAccessProbes("main").answer("claude", handle, build(probe), now + shift)
    assert caught.value.reason == reason
    assert await _nothing(executor_id, probe.challenge.binding.epoch, now)


async def test_a_foreign_room_is_refused(sqlite_db) -> None:
    _, handle, probe, now = await world()
    with pytest.raises(AttestationRejected, match="foreign_room"):
        await PgAccessProbes("other").answer("claude", handle, answer(probe), now)


async def test_only_the_bound_instance_may_answer(sqlite_db) -> None:
    executor_id, _, probe, now = await world()
    _, sibling = await enrolled()
    with pytest.raises(AttestationRejected, match="untrusted_verifier"):
        await PgAccessProbes("main").answer("claude", sibling, answer(probe), now)
    assert await _nothing(executor_id, probe.challenge.binding.epoch, now)


async def test_a_stale_handle_is_a_fixed_refusal(sqlite_db) -> None:
    _, handle, probe, now = await world()
    with pytest.raises(StaleInstance):
        await PgAccessProbes("main").answer("codex", handle, answer(probe), now)


async def test_a_grant_change_between_probe_and_answer_is_stale(sqlite_db) -> None:
    _, handle, probe, now = await world()
    await grant()
    with pytest.raises(AttestationRejected, match="stale_binding"):
        await PgAccessProbes("main").answer("claude", handle, answer(probe), now)


async def test_issue_needs_an_owner_workspace_for_this_principal_and_machine(sqlite_db) -> None:
    access = PgAccessProbes("main")
    _, handle = await enrolled()
    now = datetime.now(UTC)
    await workspace()
    await workspace("ws-codex", principal="codex")
    await workspace("ws-other-machine", machine="other")
    cases = (("ws-missing", "Vera"), ("ws-acer", "SIM"), ("ws-acer", "bad key"),
             ("ws-codex", "Vera"), ("ws-other-machine", "Vera"))
    for ws, project in cases:
        with pytest.raises(AttestationRejected, match="out_of_scope"):
            await access.issue("claude", handle, ws, project, now)
    with pytest.raises(AttestationRejected, match="out_of_scope"):
        await PgAccessProbes("other").issue("claude", handle, "ws-acer", "Vera", now)
    with pytest.raises(AttestationRejected, match="stale_binding"):
        await access.issue("claude", handle, "ws-acer", "Vera", now)
    bare = await register_instance(principal="claude")
    with pytest.raises(HelloRequired):
        await access.issue("claude", bare["instance"], "ws-acer", "Vera", now)
    with pytest.raises(StaleInstance):
        await access.issue("claude", "li_x~nope", "ws-acer", "Vera", now)
