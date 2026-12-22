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
    models_office_dispatch,
    models_office_offers,
    models_office_registry,
    models_office_routing,
    models_room_lease,
)
from vera_shared.office.executors.broker_config import parse_workers  # noqa: E402

pytestmark = pytest.mark.asyncio
PRINCIPAL = "broker-claude"


@pytest.fixture
def env(monkeypatch):
    from vera_shared.office.dispatch import shadow

    # These tests exercise the broker after routing. Allow for slow SQLite setup on CI.
    monkeypatch.setattr(shadow, "ROUTER_TIMEOUT_S", 5.0)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", f"{PRINCIPAL}=claude@acc-main")


class Sink:
    def __init__(self) -> None:
        self.seen: list = []

    async def observed(self, evidence) -> None:
        self.seen.append(evidence)


def _executor(broker: FakeBroker, access=None, evidence=None):
    from vera_shared.office.executors.broker_adapter import BrokerExecutor

    (worker,) = parse_workers(f"{PRINCIPAL}=claude@acc-main")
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
    (w,) = parse_workers(" broker-codex=codex@acc-1/2 ,")
    assert (w.principal, w.capability, w.account_id, w.max_parallel) == (
        "broker-codex", "agent:codex", "acc-1", 2)
    for bad in ("claude=claude@acc", "broker-x=gpt@acc", "broker-x=claude@acc,broker-x=codex@b"):
        with pytest.raises(ValueError):
            parse_workers(bad)
    assert parse_workers("") == ()


async def test_project_access_flag_defaults_to_no_verified_access(monkeypatch) -> None:
    from vera_shared.office.executors import broker_config as cfg
    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.registry.directory import NoVerifiedAccess

    assert [cfg.parse_access_mode(v) for v in (None, "", " none ", "Attested")] == [
        "none", "none", "none", "attested"]
    with pytest.raises(ValueError):
        cfg.parse_access_mode("pg")
    monkeypatch.delenv(cfg.ACCESS_ENV, raising=False)
    assert isinstance(cfg.configured_access(), NoVerifiedAccess)
    (worker,) = parse_workers(f"{PRINCIPAL}=claude@acc-main")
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


async def test_registration_uses_its_own_principal_and_tier(sqlite_db, env) -> None:
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow

    ex = _executor(FakeBroker())
    out = await ex.register()
    inst = await _row(sqlite_db, RoomLeaseInstanceRow, ex.holder.instance_id)
    row = await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)
    assert inst.principal == row.principal == PRINCIPAL
    assert (out["status"], out["tier"], row.runtime, row.machine) == (
        "enrolling", "primary", "aibroker-claude", "server")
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
    assert req.idempotency_key == f"office:main:t1:{task.fencing_token}"
    assert "office-access-library.md#office" in req.prompt
    assert "Проверить договор" in req.prompt and "Уточнить сроки" in req.prompt
    assert "прогон 101" in task.last_progress_text


@pytest.mark.parametrize(("broker", "reason"), [
    (FakeBroker(free=0), "busy"),
    (FakeBroker(free=0, waiting_quota=1), "quota"),
])
async def test_offer_without_capacity_is_declined(sqlite_db, env, broker, reason) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow

    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    async with sqlite_db() as s:
        offer = (await s.execute(select(OfficeOfferRow))).scalar_one()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (offer.state, offer.reason, task.lease_holder) == ("declined", reason, None)
    assert broker.submitted == []


@pytest.mark.parametrize(("code", "reason"), [
    ("disabled", "other"), ("not_allowed", "other"), ("quota", "quota"),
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


async def test_project_without_a_broker_workspace_is_released_after_accept(sqlite_db,
                                                                            env) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow

    broker = FakeBroker(projects=frozenset({"sim"}))
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    async with sqlite_db() as s:
        offer = (await s.execute(select(OfficeOfferRow))).scalar_one()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert offer.state == "accepted" and broker.submitted == []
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
        PRINCIPAL, ex.holder.instance_id, "aibroker:agent:claude:office", 101)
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
async def test_quiet_run_is_cancelled_once_the_lease_is_lost(sqlite_db, env,
                                                             taken_over) -> None:
    from datetime import timedelta

    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import tasks
    from vera_shared.room.lease_instances import register_instance
    from vera_shared.timeutil import utc_naive_now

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


async def test_submit_refusal_returns_the_task(sqlite_db, env) -> None:
    from vera_shared.db.models_room import RoomTaskRow

    broker = FakeBroker()
    broker.refuse_submit = "busy"
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex)
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert (task.status, task.lease_holder, ex.runs) == ("open", None, {})
    assert "broker refused the run (busy)" in task.note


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
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", f"{PRINCIPAL}=claude@acc-main")
    await runner.tick()
    ex = runner.executors[PRINCIPAL]
    assert (await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)).status == "ready"
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", "")
    await runner.tick()
    assert runner.executors == {}
    assert (await _row(sqlite_db, OfficeExecutorRow, ex.holder.instance_id)).status == "offline"


async def test_completed_run_with_a_pushed_branch_opens_a_pull_request(sqlite_db, env,
                                                                        monkeypatch) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.executors import broker_runs
    from vera_shared.office.executors.broker_pr import PullRequest

    opened: list[tuple] = []

    async def fake_open(published, base, task_id, title):
        opened.append((published["branch"], base, task_id, title))
        return PullRequest("https://github.com/o/r/pull/7")

    monkeypatch.setattr(broker_runs, "open_pull_request", fake_open)
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await open_task(sqlite_db, "t1")
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        row.title, row.next_action = "Поправить подпись", "Заменить текст кнопки на «Готово»"
        await s.commit()
    from vera_shared.office.dispatch import live
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    (req,) = broker.submitted
    assert "Заменить текст кнопки" in req.prompt
    assert req.publish_message == "office t1: Поправить подпись"
    broker.emit(101, "workspace.ready", project_key="office", head_sha="a" * 40, branch="main",
                fresh_clone=True)
    broker.emit(101, "workspace.published", project_key="office", branch="office/office/run-101",
                base_sha="a" * 40, head_sha="b" * 40, files=1)
    broker.emit(101, "run.completed", final_text="done")
    await ex.pump()
    task = await _row(sqlite_db, RoomTaskRow, ("main", "t1"))
    assert opened == [("office/office/run-101", "main", "t1", "office t1: Поправить подпись")]
    assert task.status == "blocked" and task.note.startswith("PR https://github.com/o/r/pull/7")
    assert "ветка office/office/run-101" in task.last_progress_text


async def test_pull_request_needs_a_mapped_repo_and_a_token(monkeypatch, tmp_path) -> None:
    import httpx
    from vera_shared.office.executors import broker_pr

    published = {"project_key": "vera3", "branch": "office/vera3/run-5"}
    monkeypatch.delenv(broker_pr.TOKEN_FILE_ENV, raising=False)
    monkeypatch.setenv(broker_pr.REPOS_ENV, "vera3=zapleo/muai, bad, x=y")
    assert broker_pr.github_repos() == {"vera3": "zapleo/muai"}
    assert (await broker_pr.open_pull_request(published, "master", "t", "x")).reason == "token_missing"
    token = tmp_path / "tok"
    token.write_text("secret-token\n")
    monkeypatch.setenv(broker_pr.TOKEN_FILE_ENV, str(token))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"html_url": "https://github.com/zapleo/muai/pull/9"})

    pr = await broker_pr.open_pull_request(published, "master", "t1", "office t1: x",
                                           transport=httpx.MockTransport(handler))
    assert pr.url == "https://github.com/zapleo/muai/pull/9"
    (request,) = seen
    assert request.url.path == "/repos/zapleo/muai/pulls"
    assert request.headers["Authorization"] == "Bearer secret-token"
    refused = await broker_pr.open_pull_request(
        published, "master", "t1", "x", transport=httpx.MockTransport(lambda r: httpx.Response(422)))
    assert refused.url is None and refused.reason == "github_http_422"
    assert (await broker_pr.open_pull_request({**published, "project_key": "other"}, "master",
                                              "t", "x")).reason == "repo_unmapped"
