"""Доступ исполнителя брокера к проекту: nonce Office, репозиторий из записи владельца, срок,
отзыв и отказ без доказательства. Синтетический брокер на SQLite."""
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import REPO  # noqa: E402
from office_broker_fake import FakeBroker  # noqa: E402
from office_e4_synthetic import set_policy  # noqa: E402
from test_office_broker_executor import (  # noqa: E402, F401
    MODEL,
    PRINCIPAL,
    _offered,
    env,
)
from vera_shared.office.executors.broker_access import WorkspaceChecks  # noqa: E402
from vera_shared.office.executors.broker_adapter import BrokerExecutor  # noqa: E402
from vera_shared.office.executors.broker_config import parse_workers  # noqa: E402
from vera_shared.office.executors.broker_evidence import workspace_id_of  # noqa: E402
from vera_shared.office.registry.access_workspaces_service import (  # noqa: E402
    WORKSPACE_RE,
    WorkspaceGrant,
    list_workspaces,
    register_workspace,
    revoke_workspace,
)
from vera_shared.office.registry.pg_project_access import PgProjectAccess  # noqa: E402

pytestmark = pytest.mark.asyncio
WORKSPACE = "aibroker-claude-office"
ACCESS = PgProjectAccess("main")


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


async def _register(workspace_id: str = WORKSPACE, **changes: str) -> None:
    await register_workspace(WorkspaceGrant(**{
        "workspace_id": workspace_id, "room": "main", "project": "Office", "repo": REPO,
        "principal": PRINCIPAL, "machine": "server",
        "path": "/var/lib/aibroker/executor-workspaces/office", **changes}),
        by="owner", reason="тест")


async def _world(db, *, workspace: bool = True):
    broker, clock = FakeBroker(), Clock()
    (worker,) = parse_workers(f"{PRINCIPAL}=claude:{MODEL}@acc-main")
    checks = WorkspaceChecks(broker, ACCESS, clock=clock)
    ex = BrokerExecutor(worker, broker, access=ACCESS)
    await ex.register()
    await ex.tick()
    await set_policy(db, [PRINCIPAL])
    if workspace:
        await _register()
    return broker, clock, checks, ex


async def _verified(ex, clock) -> frozenset[str]:
    return await ACCESS.verified(ex.holder.instance_id, ex.holder.epoch, clock())


async def test_checked_workspace_lets_the_executor_accept(sqlite_db, env) -> None:  # noqa: F811
    broker, clock, checks, ex = await _world(sqlite_db)
    assert await _verified(ex, clock) == frozenset()
    assert await checks.refresh(ex.holder) == {"office": "ok"}
    assert await _verified(ex, clock) == {"office"}
    await _offered(sqlite_db, ex)
    assert len(broker.submitted) == 1


async def test_no_owner_record_means_no_check_and_no_accept(sqlite_db, env) -> None:  # noqa: F811
    broker, clock, checks, ex = await _world(sqlite_db, workspace=False)
    assert await checks.refresh(ex.holder) == {"office": "no_registered_workspace"}
    await _offered(sqlite_db, ex)
    assert broker.checked == [] and broker.submitted == [] and ex.runs == {}
    assert await list_workspaces() == []


async def test_absent_check_refuses_the_accept(sqlite_db, env) -> None:  # noqa: F811
    broker, _, _, ex = await _world(sqlite_db)
    await _offered(sqlite_db, ex)
    assert broker.submitted == [] and ex.runs == {}


@pytest.mark.parametrize(("checkout", "reason"), [
    ({"repo": "someone/else"}, "wrong_repo"), ({"nonce": "stale"}, "wrong_nonce"),
    ({"project_key": "sim"}, "wrong_project"), ({"remote_head": "b" * 40}, "stale_checkout"),
    ({"local_head": "", "remote_head": ""}, "stale_checkout"),
])
async def test_failed_check_withdraws_the_earlier_proof(
        sqlite_db, env, checkout, reason) -> None:  # noqa: F811
    broker, clock, checks, ex = await _world(sqlite_db)
    await checks.refresh(ex.holder)
    clock.now += timedelta(minutes=31)
    assert await _verified(ex, clock) == {"office"}
    broker.checkout = checkout
    assert await checks.refresh(ex.holder) == {"office": reason}
    assert await _verified(ex, clock) == frozenset()


@pytest.mark.parametrize(("code", "kept"), [
    ("busy", True), ("quota", True), ("disabled", False), ("not_allowed", False), ("no_repo", False),
    ("unavailable", False), ("timeout", False), ("git_failed", False), ("bad_request", False),
])
async def test_refusal_withdraws_the_proof_unless_nothing_was_checked(
        sqlite_db, env, code, kept) -> None:  # noqa: F811
    broker, clock, checks, ex = await _world(sqlite_db)
    await checks.refresh(ex.holder)
    clock.now += timedelta(minutes=31)
    broker.check_refusal = code
    assert await checks.refresh(ex.holder) == {"office": f"broker_{code}"}
    assert bool(await _verified(ex, clock)) is kept
    assert await checks.refresh(ex.holder) == {}  # повтор — после паузы
    clock.now += timedelta(minutes=15)
    assert await _verified(ex, clock) == frozenset()


async def test_first_check_that_times_out_is_retried_and_proves_nothing(
        sqlite_db, env) -> None:  # noqa: F811
    broker, clock, checks, ex = await _world(sqlite_db)
    broker.check_refusal = "timeout"  # 504: брокер ещё докачивает большой репозиторий
    assert await checks.refresh(ex.holder) == {"office": "broker_timeout"}
    assert await _verified(ex, clock) == frozenset()
    broker.check_refusal = None
    assert await checks.refresh(ex.holder) == {}
    clock.now += timedelta(minutes=2, seconds=1)
    assert await checks.refresh(ex.holder) == {"office": "ok"}
    assert await _verified(ex, clock) == {"office"}


async def test_longer_retry_after_is_respected(sqlite_db, env) -> None:  # noqa: F811
    broker, clock, checks, ex = await _world(sqlite_db)
    broker.check_refusal, broker.check_retry_after = "quota", 300
    assert await checks.refresh(ex.holder) == {"office": "broker_quota"}
    broker.check_refusal = None
    clock.now += timedelta(minutes=4)
    assert await checks.refresh(ex.holder) == {}
    clock.now += timedelta(minutes=1, seconds=1)
    assert await checks.refresh(ex.holder) == {"office": "ok"}


async def test_nonce_fits_the_broker_pattern(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    import re

    broker, _, checks, ex = await _world(sqlite_db)
    real, seen = broker.workspace_check, []

    async def spy(capability, project, nonce):
        seen.append(nonce)
        return await real(capability, project, nonce)

    monkeypatch.setattr(broker, "workspace_check", spy)
    await checks.refresh(ex.holder)
    assert re.fullmatch(r"[A-Za-z0-9_-]{16,200}", seen[0])


async def test_nonce_answer_after_sixty_seconds_is_refused(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    broker, clock, checks, ex = await _world(sqlite_db)
    fast = broker.workspace_check

    async def slow(*args):
        clock.now += timedelta(seconds=61)
        return await fast(*args)

    monkeypatch.setattr(broker, "workspace_check", slow)
    assert await checks.refresh(ex.holder) == {"office": "expired"}
    assert await _verified(ex, clock) == frozenset()


@pytest.mark.parametrize("change", ["epoch", "grant", "workspace", "machine"])
async def test_server_side_change_withdraws_the_proof(
        sqlite_db, env, change) -> None:  # noqa: F811
    from vera_shared.office.registry import enrollment
    from vera_shared.office.routing.grants_service import set_project_grants
    from vera_shared.room.lease_instances import register_instance

    _, clock, checks, ex = await _world(sqlite_db)
    await checks.refresh(ex.holder)
    assert await _verified(ex, clock) == {"office"}
    who, epoch = ex.holder, ex.holder.epoch
    if change == "epoch":
        epoch = (await register_instance(principal=PRINCIPAL, resume=who.instance))["epoch"]
    elif change == "grant":
        await set_project_grants(room="main", project="Office", principals=["claude"],
                                 changed_by="owner", reason="тест")
    elif change == "workspace":
        await revoke_workspace(WORKSPACE, by="owner", reason="тест")
    else:
        await enrollment.office_hello(PRINCIPAL, who.instance, enrollment.HelloClaim(
            "aibroker-claude", "other", "acc-main", ("office",)))
    assert await ACCESS.verified(who.instance_id, epoch, clock()) == frozenset()
    assert await ACCESS.verified(who.instance_id, who.epoch, clock()) == frozenset()
    if change == "grant":
        assert await checks.refresh(who) == {"office": "not_granted"}


async def test_new_owner_record_after_a_revoke_is_found(sqlite_db, env) -> None:  # noqa: F811
    _, clock, checks, ex = await _world(sqlite_db)
    await revoke_workspace(WORKSPACE, by="owner", reason="тест")
    await _register(f"{WORKSPACE}-2")
    assert await checks.refresh(ex.holder) == {"office": "ok"}
    assert await _verified(ex, clock) == {"office"}


async def test_repo_matches_whatever_the_letter_case(sqlite_db, env) -> None:  # noqa: F811
    broker, clock, checks, ex = await _world(sqlite_db, workspace=False)
    await _register(repo="Zapleoceo/AIbroker")
    broker.checkout = {"repo": "zapleoceo/AIBroker"}
    assert await checks.refresh(ex.holder) == {"office": "ok"}
    assert await _verified(ex, clock) == {"office"}


async def test_workspace_id_fits_the_registry_pattern() -> None:
    assert workspace_id_of("agent:claude", "office") == WORKSPACE
    assert WORKSPACE_RE.fullmatch(WORKSPACE)


async def test_checks_run_only_in_attested_mode(sqlite_db, monkeypatch, env) -> None:  # noqa: F811
    from vera_shared.office.executors.broker_config import ACCESS_ENV
    from vera_shared.office.executors.broker_runner import BrokerExecutors

    for mode, expected in (("", False), ("none", False), ("attested", True)):
        monkeypatch.setenv(ACCESS_ENV, mode)
        (ex,) = (await BrokerExecutors(FakeBroker).reconcile()).values()
        assert (ex._checks is not None) is expected


async def test_background_check_is_single_and_stops_with_the_executor(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    import asyncio

    broker, clock, checks, ex = await _world(sqlite_db)
    started, cancelled = asyncio.Event(), []

    async def hanging(*_):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(broker, "workspace_check", hanging)
    ex._checks = checks
    await ex.tick()
    await asyncio.wait_for(started.wait(), timeout=5)
    first = checks._task
    clock.now += timedelta(minutes=5)
    await ex.tick()
    assert checks._task is first
    await ex.stop()
    assert cancelled == [True] and first.cancelled()
