"""Исполнители брокера (вариант D) на SQLite: отдельный принципал, проба → ready, accept
только при свободном слоте брокера (иначе decline busy/quota; проект без каталога брокера — release после accept), события прогона →
progress под fencing, сбой и квота → fenced release с чекпоинтом, флаг пуст — ничего."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_broker_fake import FakeBroker  # noqa: E402
from office_e4_synthetic import (  # noqa: E402
    SyntheticAccess,
    open_task,
    router,
    set_policy,
)
from vera_shared.db import (  # noqa: F401, E402 — таблицы для sqlite_db
    models_office_access,
    models_office_dispatch,
    models_office_offers,
    models_office_registry,
    models_office_routing,
    models_room_lease,
)
from vera_shared.office.executors.broker_config import parse_workers  # noqa: E402

pytestmark = pytest.mark.asyncio
PRINCIPAL = "broker-claude"
MODEL = "claude-sonnet-5-5"


@pytest.fixture
def env(monkeypatch):
    from vera_shared.office.dispatch import shadow

    # These tests exercise the broker after routing. Allow for slow SQLite setup on CI.
    monkeypatch.setattr(shadow, "ROUTER_TIMEOUT_S", 5.0)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")  # здесь проверяется раздача оферами
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", f"{PRINCIPAL}=claude:{MODEL}@acc-main")


class Sink:
    def __init__(self) -> None:
        self.seen: list = []

    async def observed(self, evidence) -> None:
        self.seen.append(evidence)


def _executor(broker: FakeBroker, access=None, evidence=None):
    from vera_shared.office.executors.broker_adapter import BrokerExecutor

    (worker,) = parse_workers(f"{PRINCIPAL}=claude:{MODEL}@acc-main")
    return BrokerExecutor(worker, broker, access=access or SyntheticAccess(), evidence=evidence)


async def _row(db, model, key):
    async with db() as s:
        return await s.get(model, key)


async def _ready(db, broker: FakeBroker, **kw):
    ex = _executor(broker, **kw)
    await ex.register()
    await ex.tick()
    await set_policy(db, [PRINCIPAL])
    return ex


async def _offered(db, ex, task_id: str = "t1") -> str:
    from vera_shared.office.dispatch import live

    await open_task(db, task_id)
    assert await live.offer_due(router(), "main", task_id) == 1
    await ex.tick()
    return task_id


async def test_principal_must_be_a_separate_broker_principal() -> None:
    (w,) = parse_workers(" broker-codex=codex:gpt-6.1-sol@acc-1/2 ,")
    assert (w.principal, w.capability, w.account_id, w.model, w.max_parallel) == (
        "broker-codex", "agent:codex", "acc-1", "gpt-6.1-sol", 2)
    for bad in ("claude=claude:m@acc", "broker-x=gpt:m@acc",
                "broker-x=claude:m@acc,broker-x=codex:m@b"):
        with pytest.raises(ValueError):
            parse_workers(bad)
    for no_model in ("broker-x=claude@acc", "broker-x=claude:@acc"):
        with pytest.raises(ValueError, match="the model is required"):
            parse_workers(no_model)
    assert parse_workers("") == ()


def test_kimi_worker_is_exactly_one_and_disabled_by_default(monkeypatch) -> None:
    from vera_shared.office.executors import broker_config as cfg
    from vera_shared.office.executors.developer_settings import DeveloperSettings

    old = "broker-codex=codex:gpt-6.1-sol@owner/2"
    kimi = "broker-opencode-kimi=opencode:kimi-k3.1-pro@owner/1"
    workers = parse_workers(f"{old},{kimi}")
    w = workers[-1]
    assert (w.capability, w.max_parallel, w.account_id) == ("agent:opencode", 1, "owner")
    assert w.may_run("kimi-k3.1-pro") and not w.may_run("glm-5.4")
    with pytest.raises(ValueError):
        parse_workers(kimi.replace("/1", "/2"))
    with pytest.raises(ValueError):
        parse_workers(kimi.replace("kimi-k3.1-pro", "glm-5.4"))
    with pytest.raises(ValueError):
        parse_workers(kimi.replace("@owner", "@other"))
    with pytest.raises(ValueError):
        parse_workers(kimi.replace("broker-opencode-kimi", "broker-other"))
    overridden = DeveloperSettings("glm-5.4", None, 16).over(w)
    assert (overridden.model, overridden.max_parallel) == (w.model, 1)
    monkeypatch.setenv(cfg.ENV, f"{old},{kimi}")
    assert cfg.configured_workers() == workers
    monkeypatch.setenv(cfg.ENV, old)
    assert cfg.configured_workers() == (workers[0],)


def test_old_broker_cannot_admit_kimi_even_with_capacity() -> None:
    from dataclasses import replace
    from types import SimpleNamespace

    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.executors.broker_port import BrokerAccount, BrokerCapacity

    w, = parse_workers("broker-opencode-kimi=opencode:kimi-k3.1-pro@owner/1")
    executor = BrokerExecutor(w, FakeBroker(), board=SimpleNamespace(gated_for=lambda member: True))
    cap = BrokerCapacity("agent:opencode", True, 3, 0, 0, 3, frozenset({"muai"}),
                         BrokerAccount("owner"))
    seen = executor._seen(cap)
    assert not seen.enabled and not seen.projects and seen.free == 0
    seen = executor._seen(replace(cap, opencode_developer_ready=True))
    assert seen.enabled and seen.slots == seen.free == 1
    seen = executor._seen(replace(cap, opencode_developer_ready=True, in_flight=1))
    assert seen.free == 0


@pytest.mark.parametrize(("mode", "kimi_enabled"), [("off", False), ("shadow", True), ("on", True)])
async def test_runner_requires_a_resource_gate_for_kimi(sqlite_db, monkeypatch, mode, kimi_enabled) -> None:
    from vera_shared.office.executors import broker_runner
    from vera_shared.office.executors.broker_scale import ScaleBoard
    from vera_shared.office.executors.broker_scale_settings import ScaleSettings

    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS",
                       "broker-codex=codex:gpt-6.1-sol@owner/5,"
                       "broker-opencode-kimi=opencode:kimi-k3.1-pro@owner/1")
    monkeypatch.setattr(broker_runner, "configured_access", lambda: SyntheticAccess())
    runner = broker_runner.BrokerExecutors(FakeBroker, board=ScaleBoard(ScaleSettings(mode=mode)))
    executors = await runner.reconcile()
    assert ("broker-opencode-kimi" in executors) is kimi_enabled
    assert executors["broker-codex"].worker.max_parallel == 5


async def test_sixteen_slots_are_available_to_both_worker_kinds() -> None:
    workers = parse_workers(
        "broker-codex=codex:gpt-6.1-sol@one/5,broker-capped=codex:gpt-6.1-sol@two/9,"
        "broker-claude=claude:sonnet@three/5,broker-default=codex:gpt-6.1-sol@four"
    )
    assert [worker.max_parallel for worker in workers] == [5, 9, 5, 1]


async def test_project_access_flag_defaults_to_no_verified_access(monkeypatch) -> None:
    from vera_shared.office.executors import broker_config as cfg
    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.registry.directory import NoVerifiedAccess

    monkeypatch.setenv(cfg.ACCESS_ENV, "pg")
    assert isinstance(cfg.configured_access(), NoVerifiedAccess)
    monkeypatch.delenv(cfg.ACCESS_ENV, raising=False)
    assert isinstance(cfg.configured_access(), NoVerifiedAccess)
    (worker,) = parse_workers(f"{PRINCIPAL}=claude:{MODEL}@acc-main")
    assert isinstance(BrokerExecutor(worker, FakeBroker())._access, NoVerifiedAccess)


async def test_attested_access_is_loaded_lazily_or_refuses_to_start(monkeypatch) -> None:
    import types

    from vera_shared.office.executors import broker_config as cfg
    from vera_shared.office.executors.broker_runner import BrokerExecutors

    class Attested:
        def __init__(self, room: str) -> None:
            self.room = room

    monkeypatch.setenv(cfg.ACCESS_ENV, "attested")
    monkeypatch.setitem(sys.modules, cfg.ACCESS_MODULE, None)
    with pytest.raises(RuntimeError, match=cfg.ACCESS_CLASS):
        BrokerExecutors(FakeBroker)
    module = types.ModuleType(cfg.ACCESS_MODULE)
    module.PgProjectAccess = Attested  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, cfg.ACCESS_MODULE, module)
    access = BrokerExecutors(FakeBroker)._access
    assert isinstance(access, Attested) and access.room == cfg.ACCESS_ROOM


@pytest.mark.parametrize(("model", "name"), [
    ("gpt-6.1-sol", "GPT-6.1 Sol · Hetzner"),
    ("claude-opus-5-6", "Claude Opus 5.6 · Hetzner"),
    ("other-model", "other-model · Hetzner"),
])
def test_the_name_people_see_is_the_model_and_the_server(model, name) -> None:
    worker, = parse_workers(f"broker-codex=codex:{model}@owner")
    assert worker.display_name == name


async def test_registration_uses_its_own_principal_and_tier(sqlite_db, env) -> None:
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow

    ex = _executor(FakeBroker())
    out = await ex.register()
    inst = await _row(sqlite_db, RoomLeaseInstanceRow, ex.holder.instance_id)
    row = await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)
    assert inst.principal == row.principal == PRINCIPAL
    assert inst.label == ex.worker.display_name
    assert (out["status"], out["tier"], row.runtime, row.machine) == (
        "enrolling", "primary", "aibroker-claude", "server")
    assert (row.model, row.hardware) == ({"declared": MODEL}, {"name": "Hetzner"})
    assert row.account_label is None and row.limits is None  # сервер их не знает
    assert row.projects_available == ["office"]


async def test_probe_makes_it_ready_only_while_the_broker_answers(sqlite_db, env) -> None:
    from vera_shared.db.models_office_registry import OfficeExecutorRow

    broker = FakeBroker()
    broker.down = True
    ex = _executor(broker)
    await ex.register()
    await ex.tick()
    assert (await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)).status == "enrolling"
    broker.down = False
    ex2 = _executor(broker)
    await ex2.register()
    await ex2.tick()
    assert (await _row(sqlite_db, OfficeExecutorRow, ex2.holder.instance_id)).status == "ready"


async def test_offer_is_accepted_with_capacity_and_submits_one_run(sqlite_db, env) -> None:
    from vera_shared.db.models_console import ConsoleStudioItemRow
    from vera_shared.db.models_room import RoomTaskRow

    async with sqlite_db() as db:
        db.add(ConsoleStudioItemRow(kind="inbox_agent_rules", id=PRINCIPAL, body={"text": "Проверить договор"}))
        db.add(ConsoleStudioItemRow(kind="inbox_project_rules", id="office", body={"text": "Уточнить сроки"}))
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    (req,) = broker.submitted
    assert (task.lease_holder, task.holder_instance) == (PRINCIPAL, ex.holder.instance_id)
    assert (req.capability, req.account_id, req.project_key) == ("agent:claude", "acc-main", "office")
    assert req.model == MODEL
    assert req.idempotency_key == f"office:main:t1:{task.fencing_token}"
    assert "office-access-library.md#office" in req.prompt
    assert "Проверить договор" in req.prompt and "Уточнить сроки" in req.prompt
    assert "прогон 101" in task.last_progress_text


@pytest.mark.parametrize(("state", "reason"), [
    ({}, "busy"),
    ({"waiting_quota": 1}, "quota"),
    ({"enabled": False}, "disabled"),  # agent:claude у брокера сейчас выключен
])
async def test_offer_without_capacity_is_declined(sqlite_db, env, state, reason) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    vars(broker).update(free=0, **state)  # слот заняли после последней заявки
    await _offered(sqlite_db, ex)
    async with sqlite_db() as s:
        offer = (await s.execute(select(OfficeOfferRow))).scalar_one()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (offer.state, offer.reason, task.lease_holder) == ("declined", reason, None)
    assert broker.submitted == [] and ex._claimed == frozenset()
    await ex.tick()
    async with sqlite_db() as s:
        assert len((await s.execute(select(OfficeOfferRow))).all()) == 1


@pytest.mark.parametrize(("code", "reason"), [
    ("disabled", "disabled"), ("not_allowed", "disabled"), ("quota", "quota"),
    ("unavailable", "busy"),
])
async def test_capacity_refusal_keeps_its_meaning_in_the_decline(sqlite_db, env, code,
                                                                 reason) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.capacity_refusal = code
    await _offered(sqlite_db, ex)
    async with sqlite_db() as s:
        offer = (await s.execute(select(OfficeOfferRow))).scalar_one()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (offer.state, offer.reason, task.lease_holder) == ("declined", reason, None)
    assert broker.submitted == [] and ex.runs == {}


async def test_no_free_offered_project_is_declined_before_accept(sqlite_db, env) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.projects = frozenset({"sim"})  # заняли после последней заявки
    await _offered(sqlite_db, ex)
    async with sqlite_db() as s:
        offer = (await s.execute(select(OfficeOfferRow))).scalar_one()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (offer.state, offer.reason) == ("declined", "busy")
    assert (task.status, task.lease_holder, task.fencing_token) == ("open", None, 0)


async def test_quota_wait_declines_the_next_offers_until_the_reset(sqlite_db, env) -> None:
    from datetime import timedelta

    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.timeutil import utc_naive_now

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.emit(101, "run.waiting_quota", attempt=1,
                not_before=(utc_naive_now() + timedelta(hours=1)).isoformat())
    await ex.pump()
    assert broker.cancelled == [101] and ex.runs == {}
    await ex._hello(frozenset({"office"}))  # офер по заявке, которая не успела обновиться
    await _offered(sqlite_db, ex, "t2")
    async with sqlite_db() as s:
        offer = (await s.execute(select(OfficeOfferRow).where(
            OfficeOfferRow.task_id == "t2"))).scalar_one()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t2"))
    assert (offer.state, offer.reason, task.fencing_token) == ("declined", "quota", 0)
    assert len(broker.submitted) == 1


async def test_project_busy_among_several_is_released_after_accept(sqlite_db, env,
                                                                    monkeypatch) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow

    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office,Sim")
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    broker.projects = frozenset({"sim"})
    await _offered(sqlite_db, ex)
    async with sqlite_db() as s:
        offer = (await s.execute(select(OfficeOfferRow))).scalar_one()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (offer.state, offer.reason, broker.submitted) == ("accepted", "returned_busy", [])
    assert (task.status, task.lease_holder) == ("open", None)


async def test_production_access_refuses_the_accept(sqlite_db, env) -> None:
    from vera_shared.office.registry.directory import NoVerifiedAccess

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker, access=NoVerifiedAccess())
    await _offered(sqlite_db, ex)
    assert broker.submitted == [] and ex.runs == {}


async def test_events_become_fenced_progress_and_workspace_evidence(sqlite_db, env) -> None:
    from vera_shared.db.models_room import RoomTaskRow

    broker, sink = FakeBroker(), Sink()
    ex = await _ready(sqlite_db, broker, evidence=sink)
    await _offered(sqlite_db, ex)
    broker.emit(101, "run.started")
    broker.emit(101, "workspace.ready", project_key="office", head_sha="a" * 40, branch="master")
    broker.emit(101, "message.delta", text="secret thoughts")
    broker.emit(101, "tool.call", call_id="c1", name="Edit")
    await ex.pump()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert "рабочий каталог office @ aaaaaaaaaaaa" in task.last_progress_text
    assert "инструмент Edit" in task.last_progress_text
    assert "secret" not in task.last_progress_text
    (seen,) = sink.seen
    assert (seen.principal, seen.instance_id, seen.workspace_id, seen.broker_run_id) == (
        PRINCIPAL, ex.holder.instance_id, "aibroker-claude-office", 101)
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "t1"))).fencing_token += 1  # аренду перехватили
        await s.commit()
    broker.emit(101, "file.changed", path="a.py")
    await ex.pump()
    assert broker.cancelled == [101] and ex.runs == {}
    assert "a.py" not in (await _row(sqlite_db, RoomTaskRow, ("main", "t1"))).last_progress_text


async def _progress_count(db) -> int:
    from vera_shared.db.models_room import RoomTaskEventRow

    async with db() as s:
        kinds = (await s.execute(select(RoomTaskEventRow.kind).where(
            RoomTaskEventRow.task_id == "t1", RoomTaskEventRow.agent == PRINCIPAL))).scalars()
        return list(kinds).count("progress")


@pytest.mark.parametrize("taken_over", [False, True])
async def test_quiet_run_is_cancelled_once_the_lease_is_lost(sqlite_db, env, monkeypatch,
                                                             taken_over) -> None:
    from datetime import timedelta

    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import claim_gate, tasks
    from vera_shared.room.lease_instances import register_instance
    from vera_shared.timeutil import utc_naive_now

    async def closed(*_) -> None:  # карточку с живым прогоном ворота сами не отдают
        return None

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    await ex.tick()
    assert broker.cancelled == [] and ("main", "t1") in ex.runs
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "t1"))).lease_until = (
            utc_naive_now() - timedelta(seconds=1))
        await s.commit()
    if taken_over:
        other = (await register_instance(principal="claude"))["instance"]
        with monkeypatch.context() as patched:
            patched.setattr(claim_gate, "open_mark", closed)
            await tasks.claim(room="main", task_id="t1", agent="claude", lease_seconds=600,
                              instance=other)
    progress = await _progress_count(sqlite_db)
    await ex.tick()
    assert broker.cancelled == [101] and ex.runs == {}
    await ex.tick()
    assert broker.cancelled == [101] and len(broker.submitted) == 1
    assert await _progress_count(sqlite_db) == progress
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert task.lease_holder == ("claude" if taken_over else PRINCIPAL)


@pytest.mark.parametrize(("kind", "payload", "status", "cancelled"), [
    ("run.failed", {"error_class": "adapter_error", "message": "boom"}, "open", []),
    ("run.waiting_quota", {"not_before": "2026-12-13T10:00:00", "attempt": 1}, "open", [101]),
    ("run.completed", {"final_text": "patched"}, "blocked", []),
])
async def test_run_end_releases_with_a_checkpoint(sqlite_db, env, kind, payload, status,
                                                  cancelled) -> None:
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    broker.emit(101, kind, **payload)
    await ex.pump()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (task.status, task.lease_holder, ex.runs) == (status, None, {})
    assert task.note.startswith("checkpoint: broker run 101")
    assert broker.cancelled == cancelled
    async with sqlite_db() as s:
        kinds = (await s.execute(select(RoomTaskEventRow.kind).where(
            RoomTaskEventRow.task_id == "t1"))).scalars().all()
    assert "released" in kinds


@pytest.mark.parametrize("code", ["busy", "disabled"])
async def test_submit_refusal_returns_the_task_once(sqlite_db, env, code) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import live

    broker = FakeBroker()
    broker.refuse_submit = code
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (task.status, task.lease_holder, ex.runs) == ("open", None, {})
    assert f"broker refused the run ({code})" in task.note
    assert await live.offer_due(router(), "main", "t1") == 0  # этому же экземпляру не вернётся


async def test_empty_flag_registers_nothing_and_removal_stops(sqlite_db, env, monkeypatch) -> None:
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
    from vera_shared.office.executors.broker_runner import BrokerExecutors

    made: list[FakeBroker] = []

    def factory() -> FakeBroker:
        made.append(FakeBroker())
        return made[-1]

    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", "")
    runner = BrokerExecutors(factory, access=SyntheticAccess())
    await runner.tick()
    async with sqlite_db() as s:
        assert (await s.execute(select(RoomLeaseInstanceRow))).first() is None
    assert made == [] and runner.executors == {}
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", f"{PRINCIPAL}=claude:{MODEL}@acc-main")
    await runner.tick()
    ex = runner.executors[PRINCIPAL]
    assert (await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)).status == "ready"
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", "")
    await runner.tick()
    assert runner.executors == {}
    assert (await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)).status == "offline"
