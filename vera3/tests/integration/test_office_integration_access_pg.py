"""Интеграционное дерево #160+#173+#168 на живом Postgres (Dot): задача → офер → accept →
исполнитель брокера, только синтетика. Брокер — httpx.MockTransport под настоящим
HttpBrokerJobs (контракт AIbroker#216: профиль без привязок — 503, проект привязан к
чужому репозиторию — 403); доступ — настоящий PgProjectAccess по пробе 077. Прогонов
брокера ни в одном сценарии нет, аренда после отказа не держится."""
from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import answer  # noqa: E402
from office_e4_synthetic import open_task, set_policy  # noqa: E402

BROKER = "broker-claude"
REPO_A, REPO_B = "synthetic/office-a", "synthetic/office-b"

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
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"claude:primary,{BROKER}:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", f"{BROKER}=claude@acct-synthetic")
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


class SyntheticBroker:
    """HTTP-сторона брокера: профиль работает с REPO_A; bindings — проект → репозиторий."""

    def __init__(self, bindings: dict[str, str], advertised: tuple[str, ...]) -> None:
        self.bindings, self.advertised = bindings, advertised
        self.capacity_status = 200
        self.calls: list[tuple[str, str, int]] = []
        self.started: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        response = self._route(request)
        self.calls.append((request.method, request.url.path, response.status_code))
        return response

    def _route(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/agent/executor/capacity":
            if self.capacity_status != 200:
                return httpx.Response(self.capacity_status)
            return httpx.Response(200, json={"enabled": True, "slots": 2, "in_flight": 0,
                                             "waiting_quota": 0, "free": 2,
                                             "projects": list(self.advertised)})
        if request.method == "POST" and request.url.path == "/v1/agent/runs":
            body = json.loads(request.content)
            if not self.bindings:
                return httpx.Response(503)
            if self.bindings.get(body["project_key"]) != REPO_A:
                return httpx.Response(403)
            self.started.append(body)
            return httpx.Response(201, json={"run_id": len(self.started)})
        return httpx.Response(404)


def _router(access: Any):
    from vera_shared.office.dispatch.route_adapter import SolRouter
    from vera_shared.office.registry.directory import (
        PgExecutorDirectory,
        PgExecutorIndex,
    )
    from vera_shared.office.routing.pg_policy import GrantPolicy, PgRulesSource

    return SolRouter(room="main", projects=None, policy=GrantPolicy(PgExecutorIndex()),
                     rules=PgRulesSource(), directory=PgExecutorDirectory(access))


async def _issue(principal: str, handle: str, machine: str, workspace_id: str):
    from vera_shared.office.registry.access_probes import PgAccessProbes
    from vera_shared.office.registry.access_workspaces_service import (
        WorkspaceGrant,
        register_workspace,
    )

    await register_workspace(WorkspaceGrant(workspace_id, "main", "Office", REPO_A, principal,
                                            machine, f"/srv/synthetic/{workspace_id}"),
                             by="test", reason="синтетика")
    return await PgAccessProbes("main").issue(principal, handle, workspace_id, "Office",
                                              datetime.now(UTC))


async def _snapshot(db, task_id: str) -> tuple[Any, list[Any], list[tuple[str, str | None]]]:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

    async with db() as s:
        task = await s.get(RoomTaskRow, ("main", task_id))
        offers = (await s.execute(select(OfficeOfferRow).where(
            OfficeOfferRow.task_id == task_id))).scalars().all()
        events = (await s.execute(select(RoomTaskEventRow.kind, RoomTaskEventRow.text).where(
            RoomTaskEventRow.task_id == task_id).order_by(RoomTaskEventRow.id))).all()
    return task, list(offers), [tuple(e) for e in events]


async def _broker_world(db, broker: SyntheticBroker):
    """Готовый исполнитель брокера с настоящей пробой доступа к Office и офером задачи t1."""
    from vera_shared.office.dispatch import live
    from vera_shared.office.executors.broker_http import HttpBrokerJobs
    from vera_shared.office.executors.broker_runner import BrokerExecutors
    from vera_shared.office.registry.access_probes import PgAccessProbes
    from vera_shared.office.registry.pg_project_access import PgProjectAccess

    await set_policy(db, [BROKER])
    access = PgProjectAccess("main")
    runner = BrokerExecutors(lambda: HttpBrokerJobs(
        "http://broker.synthetic", "synthetic-key", transport=httpx.MockTransport(broker.handle)),
        access=access)
    await runner.tick()
    holder = runner.executors[BROKER].holder
    assert holder is not None
    probe = await _issue(BROKER, holder.instance, "server", "ws-broker")
    await PgAccessProbes("main").answer(BROKER, holder.instance, answer(probe), datetime.now(UTC))
    assert await access.verified(holder.instance_id, holder.epoch, datetime.now(UTC)) == {"office"}
    await open_task(db, "t1")
    assert await live.offer_due(_router(access), "main", "t1") == 1
    return runner, access


@pytest.mark.parametrize(("bindings", "advertised", "note"), [
    ({"office": REPO_B}, ("office",), "broker refused the run (not_allowed)"),
    ({}, ("office",), "broker refused the run (disabled)"),
    ({"office": REPO_A}, ("other",), "no broker workspace for the project"),
], ids=["403-foreign-repo", "503-no-bindings", "not-advertised"])
async def test_broker_refusal_ends_in_a_fenced_release_without_a_run(pg_db, bindings,
                                                                      advertised, note):
    from vera_shared.office.dispatch import live

    broker = SyntheticBroker(bindings, advertised)
    runner, access = await _broker_world(pg_db, broker)
    await runner.tick()
    task, offers, events = await _snapshot(pg_db, "t1")
    assert (task.status, task.lease_holder, task.lease_until) == ("open", None, None)
    assert task.fencing_token == 1 and task.note == f"checkpoint: {note}"
    assert [k for k, _ in events] == ["offer_sent", "claimed", "offer_accepted", "released"]
    assert events[-1][1] == f"checkpoint: {note}"
    assert [(o.state, o.accepted_fencing) for o in offers] == [("accepted", 1)]
    assert broker.started == [] and runner.executors[BROKER].runs == {}
    # Возврат в open сдвигает эпоху (#160), но брокер, вернувший задачу, её снова не
    # получает: другого исполнителя нет — офера нет, задача ждёт claim или сторожа.
    assert await live.offer_due(_router(access), "main", "t1") == 0
    assert await live.offer_due(_router(access), "main", "t1") == 0
    from vera_shared.db.models_office_dispatch import OfficeTaskDispatchRow

    async with pg_db() as s:
        assert (await s.get(OfficeTaskDispatchRow, ("main", "t1"))).offer_epoch == 2


async def test_disabled_profile_declines_the_offer_before_any_lease(pg_db):
    broker = SyntheticBroker({"office": REPO_A}, ("office",))
    runner, _ = await _broker_world(pg_db, broker)
    broker.bindings, broker.capacity_status = {}, 503
    await runner.tick()
    task, offers, events = await _snapshot(pg_db, "t1")
    assert (task.status, task.lease_holder, task.fencing_token) == ("open", None, 0)
    assert [(o.state, o.reason) for o in offers] == [("declined", "other")]
    assert [k for k, _ in events] == ["offer_sent", "offer_declined"]
    assert not any(path == "/v1/agent/runs" for _, path, _ in broker.calls)
    assert broker.started == []

