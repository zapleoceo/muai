"""Интеграционное дерево #160+#173 на живом Postgres (Dot): доступ к проекту и допуск перед
accept. Доступ — настоящий PgProjectAccess по пробе 077. Просроченный nonce доступа не
даёт; офер, выданный под допуском и доступом, после замены допуска через настоящий сервис
(append_grant под исключительной блокировкой политики) или отзыва workspace не
принимается: accept отвечает not_allowed, офер остаётся sent, аренды нет. Только
синтетика: проект Office, репозиторий synthetic/office-a."""
from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import answer  # noqa: E402
from office_e4_synthetic import (  # noqa: E402
    offered,
    open_task,
    ready_executor,
    router,
    set_policy,
)

REPO_A = "synthetic/office-a"

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    # под нагрузкой CI решение роутера дольше боевых 0,5 с; таймаут здесь не проверяется
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


def _real_router(access: Any):
    from vera_shared.office.dispatch.route_adapter import SolRouter
    from vera_shared.office.registry.directory import (
        PgExecutorDirectory,
        PgExecutorIndex,
    )
    from vera_shared.office.routing.pg_policy import GrantPolicy, PgRulesSource

    return SolRouter(room="main", projects=None, policy=GrantPolicy(PgExecutorIndex()),
                     rules=PgRulesSource(), directory=PgExecutorDirectory(access))


async def _probed(db) -> tuple[str, Any]:
    """Готовый claude с допуском к Office, workspace владельца и выданной пробой."""
    from vera_shared.office.registry.access_probes import PgAccessProbes
    from vera_shared.office.registry.access_workspaces_service import (
        WorkspaceGrant,
        register_workspace,
    )

    handle = await ready_executor()
    await set_policy(db, ["claude"])
    await register_workspace(WorkspaceGrant("ws-acer", "main", "Office", REPO_A, "claude",
                                            "acer", "/srv/synthetic/ws-acer"),
                             by="test", reason="синтетика")
    probe = await PgAccessProbes("main").issue("claude", handle, "ws-acer", "Office",
                                               datetime.now(UTC))
    return handle, probe


async def _offered_under_access(db) -> tuple[str, Any, Any]:
    """Проба отвечена в срок; офер t1 выдан настоящей маршрутизацией с PgProjectAccess."""
    from vera_shared.office.dispatch import live
    from vera_shared.office.registry.access_probes import PgAccessProbes
    from vera_shared.office.registry.pg_project_access import PgProjectAccess

    handle, probe = await _probed(db)
    await PgAccessProbes("main").answer("claude", handle, answer(probe), datetime.now(UTC))
    access = PgProjectAccess("main")
    await open_task(db, "t1")
    assert await live.offer_due(_real_router(access), "main", "t1") == 1
    return handle, access, probe.challenge.binding


async def _refused_without_lease(db, handle: str, access: Any) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.dispatch.accept import office_accept
    from vera_shared.office.ports.executor import NotAllowed

    offer = await offered(db, "t1", send=False)
    with pytest.raises(NotAllowed, match="none_eligible"):
        await office_accept("claude", handle, offer.offer_id, offer.offer_epoch, access=access)
    async with db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        row = await s.get(OfficeOfferRow, offer.offer_id)
        kinds = (await s.execute(select(RoomTaskEventRow.kind).where(
            RoomTaskEventRow.task_id == "t1"))).scalars().all()
    assert (task.status, task.lease_holder, task.holder_instance) == ("open", None, None)
    assert task.fencing_token == 0 and (row.state, row.accepted_fencing) == ("sent", None)
    assert kinds == ["offer_sent"]


async def _results(db) -> int:
    from vera_shared.db.models_office_access import OfficeAccessResultRow

    async with db() as s:
        return (await s.execute(select(func.count()).select_from(
            OfficeAccessResultRow))).scalar_one()


async def test_expired_nonce_leaves_no_access_and_accept_is_not_allowed(pg_db):
    from vera_shared.db.models_office_access import OfficeAccessProbeRow
    from vera_shared.office.dispatch import live
    from vera_shared.office.registry.access_contract import (
        CHALLENGE_TTL,
        AttestationRejected,
    )
    from vera_shared.office.registry.access_probes import PgAccessProbes
    from vera_shared.office.registry.pg_project_access import PgProjectAccess

    handle, probe = await _probed(pg_db)
    probes, access = PgAccessProbes("main"), PgProjectAccess("main")
    binding = probe.challenge.binding
    late = probe.challenge.issued_at + CHALLENGE_TTL + timedelta(seconds=1)
    with pytest.raises(AttestationRejected) as rejected:
        await probes.answer("claude", handle, answer(probe), late)
    assert rejected.value.reason == "expired"
    async with pg_db() as s:
        assert None not in (await s.execute(select(OfficeAccessProbeRow.used_at))).scalars().all()
    with pytest.raises(AttestationRejected) as again:
        await probes.answer("claude", handle, answer(probe), late)
    assert again.value.reason == "unknown_nonce"
    assert await _results(pg_db) == 0
    assert await access.verified(binding.instance_id, binding.epoch,
                                 datetime.now(UTC)) == frozenset()
    await open_task(pg_db, "t1")
    assert await live.offer_due(_real_router(access), "main", "t1") == 0
    assert await live.offer_due(router(), "main", "t1") == 1  # синтетический доступ маршрутизации
    await _refused_without_lease(pg_db, handle, access)
    fresh = await probes.issue("claude", handle, "ws-acer", "Office", datetime.now(UTC))
    await probes.answer("claude", handle, answer(fresh), datetime.now(UTC))
    assert await access.verified(binding.instance_id, binding.epoch,
                                 datetime.now(UTC)) == {"office"}


@pytest.mark.parametrize("principals", [["dot"], ["claude", "dot"]],
                         ids=["executor-removed", "re-versioned"])
async def test_grant_replaced_before_accept_is_not_allowed(pg_db, principals):
    from vera_shared.office.routing.grants_service import set_project_grants

    handle, access, binding = await _offered_under_access(pg_db)
    version = await set_project_grants(room="main", project="Office", principals=principals,
                                       changed_by="test", reason="замена допуска")
    assert version == binding.grant_version + 1
    # Привязка пробы держит версию допуска: любая новая версия гасит подтверждение,
    # даже если исполнитель в ней остался.
    assert await access.verified(binding.instance_id, binding.epoch,
                                 datetime.now(UTC)) == frozenset()
    await _refused_without_lease(pg_db, handle, access)


async def test_workspace_revoke_between_offer_and_accept_is_refused(pg_db):
    from vera_shared.office.registry.access_workspaces_service import revoke_workspace

    handle, access, binding = await _offered_under_access(pg_db)
    assert await revoke_workspace("ws-acer", by="test", reason="отзыв") is True
    assert await _results(pg_db) == 0
    assert await access.verified(binding.instance_id, binding.epoch,
                                 datetime.now(UTC)) == frozenset()
    await _refused_without_lease(pg_db, handle, access)
