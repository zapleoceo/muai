"""Architecture on a Codex executor must never fall back to the slot's Sol."""
from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import router, set_policy
from sqlalchemy import select
from test_office_broker_executor import env  # noqa: F401
from test_office_broker_model import CATALOG, CODEX, chosen  # noqa: F401
from test_office_broker_recovery import _crash, _edit, _grant, _reopen, _task
from test_office_broker_resume import OTHER, _other
from vera_shared.db.models_office_broker_runs import OfficeBrokerRunRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch import live
from vera_shared.office.executors.broker_check import submit_keyed
from vera_shared.office.executors.broker_http import HttpBrokerJobs
from vera_shared.office.executors.broker_port import BrokerRefused, BrokerRunRequest
from vera_shared.office.executors.broker_repo import Submission
from vera_shared.office.executors.broker_run_state import ActiveRun
from vera_shared.office.executors.broker_submit import _replacement

pytestmark = pytest.mark.asyncio
ASTRA = "gpt-6.2-astra"


async def _start(db, broker: FakeBroker, monkeypatch, *, field: str | None = "title") -> RoomTaskRow:
    import test_office_broker_executor as kit

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{OTHER}:primary")
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", CODEX)
    ex = await _other(broker)
    await set_policy(db, [OTHER])
    await kit.open_task(db, "t1")
    fields = {"title": "Очередь"}
    if field:
        fields[field] = "Единый пул ресурсов"
    await _edit(db, **fields)
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    return await _task(db)


@pytest.mark.parametrize("models", [None, ("opus", "astra")])
async def test_architecture_uses_catalog_with_or_without_brief(sqlite_db, env, chosen, monkeypatch, models) -> None:  # noqa: F811
    if models:
        chosen(*models)
    broker = FakeBroker()
    broker.catalog = (*CATALOG, "claude-sub/gpt-9-astra")
    card = await _start(sqlite_db, broker, monkeypatch)
    assert [r.model for r in broker.submitted] == [ASTRA]
    assert card.lease_holder == OTHER
    if models is None:
        assert "PM" not in card.last_progress_text


@pytest.mark.parametrize(("catalog", "blocked"), [
    (None, False), (("claude-sub/gpt-9-astra",), False), (CATALOG, True)])
async def test_no_downgrade_when_catalog_or_submit_fails(sqlite_db, env, monkeypatch, catalog, blocked) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.catalog = catalog
    if blocked:
        broker.forbidden_models = {ASTRA}
    card = await _start(sqlite_db, broker, monkeypatch, field="note")
    assert not broker.submitted and card.lease_holder is None and card.status == "open"
    assert "архитектур" in card.note
    assert ("not_allowed" if blocked else "Astra") in card.note


async def test_conflicting_pm_policy_returns_card(sqlite_db, env, chosen, monkeypatch) -> None:  # noqa: F811
    chosen("sonnet", "sol")
    broker = FakeBroker()
    broker.catalog = CATALOG
    card = await _start(sqlite_db, broker, monkeypatch, field="next_action")
    assert not broker.submitted and card.status == "open" and "выбор PM" in card.note


@pytest.mark.parametrize("models", [("astra", "opus"), ("opus",), ("sol", "sonnet"), None])
async def test_only_explicit_complex_class_requires_astra_on_other_cards(
        sqlite_db, env, chosen, monkeypatch, models) -> None:  # noqa: F811
    if models:
        chosen(*models)
    broker = FakeBroker()
    broker.catalog = CATALOG
    broker.forbidden_models = {ASTRA}
    card = await _start(sqlite_db, broker, monkeypatch, field=None)
    if models and "opus" in models:
        assert not broker.submitted and card.status == "open"
        assert "архитектур" not in card.note
    else:
        assert [r.model for r in broker.submitted] == ["gpt-6.1-sol"]


async def test_note_survives_late_busy_and_restart(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from vera_shared.office.executors import broker_intake

    broker = FakeBroker()
    broker.catalog = CATALOG
    submit = broker_intake.submit_run

    async def late(*args, **kwargs):
        kwargs["recheck"] = AsyncMock(return_value="busy")
        return await submit(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(broker_intake, "submit_run", late)
        row = await _start(sqlite_db, broker, monkeypatch, field="note")
    assert not broker.submitted and row.status == "open" and "архитектур" in row.note
    await _crash(sqlite_db)
    ex = await _other(broker)
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    assert [r.model for r in broker.submitted] == [ASTRA]


@pytest.mark.parametrize("accepted", [False, True])
async def test_uncertain_handoff_needs_astra_before_a_first_run(sqlite_db, env, monkeypatch, accepted) -> None:  # noqa: F811
    import test_office_broker_executor as kit
    from vera_shared.office.executors.broker_adopt import cancel_closed
    from vera_shared.room.owner_task_actions import cancel_by_owner

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{kit.PRINCIPAL}:primary,{OTHER}:primary")
    broker = FakeBroker()
    broker.catalog, broker.lose_answer = CATALOG, accepted
    broker.refuse_submit = None if accepted else "unavailable"
    first = await kit._ready(sqlite_db, broker)
    await _grant(kit.PRINCIPAL, OTHER)
    await kit.open_task(sqlite_db, "t1")
    await _edit(sqlite_db, title="Архитектура очереди")
    assert await live.offer_due(router(), "main", "t1") == 1
    await first.tick()
    assert len(broker.submitted) == int(accepted)
    await _crash(sqlite_db)
    await _reopen(sqlite_db)
    broker.refuse_submit, broker.lose_answer = None, False
    other = await _other(broker)
    assert await live.offer_due(router(), "main", "t1") == 1
    await other.tick()
    assert [r.model for r in broker.submitted] == [kit.MODEL if accepted else ASTRA]
    author = kit.PRINCIPAL if accepted else OTHER
    async with sqlite_db() as db:
        stored = await db.get(OfficeBrokerRunRow, broker.submitted[0].idempotency_key)
        marks = [e.data["broker_run"] for e in await db.scalars(select(RoomTaskEventRow)
                 .order_by(RoomTaskEventRow.id)) if "broker_run" in (e.data or {})]
        assert marks[-1]["principal"] == stored.principal == author
        assert stored.run_id == 101 and stored.request["model"] == broker.submitted[0].model
    await _crash(sqlite_db)
    restarted = await _other(broker)
    assert restarted.runs[("main", "t1")].submitter == author
    await _crash(sqlite_db)
    await cancel_by_owner(room="main", task_id="t1", reason="не нужно")
    await cancel_closed(first.holder if accepted else restarted.holder, broker)
    assert broker.cancelled == [101]


@pytest.mark.parametrize("failure", [None, "403", "busy", "unavailable", "disconnect", "restart",
                                     "late_denial", "response_lost"])
async def test_rewritten_order_requires_fresh_model_selection(sqlite_db, env, monkeypatch, failure) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.catalog, broker.refuse_submit = CATALOG, "unavailable"
    await _start(sqlite_db, broker, monkeypatch, field=None)
    assert not broker.submitted
    await _crash(sqlite_db)
    await _reopen(sqlite_db)
    await _edit(sqlite_db, title="Архитектура очереди")
    broker.refuse_submit = None
    broker.submit = AsyncMock(wraps=broker.submit)
    if failure == "403":
        broker.forbidden_models = {ASTRA}
    if failure in ("busy", "unavailable", "restart", "late_denial"):
        broker.refuse_submit = "busy" if failure == "busy" else "unavailable"
    if failure == "response_lost":
        broker.lose_answer = True
    if failure == "disconnect":
        broker.submit.side_effect = TimeoutError
    ex = await _other(broker)
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    if failure:
        assert len(broker.submitted) == int(failure == "response_lost")
        async with sqlite_db() as db:
            for event in await db.scalars(select(RoomTaskEventRow)):
                assert "conflicts" not in str(event.data)
        broker.submit.side_effect = broker.refuse_submit = None
        broker.forbidden_models = set()
        broker.lose_answer = False
        if failure == "late_denial":
            broker.forbidden_models = {ASTRA}
            ex.runs[("main", "t1")].next_check = None
            await ex.pump()
            assert (await _task(sqlite_db)).status == "open" and not broker.submitted
            broker.forbidden_models = set()
        if failure in ("403", "restart", "late_denial", "response_lost"):
            await _crash(sqlite_db)
            if failure in ("restart", "response_lost"):
                await _reopen(sqlite_db)
            ex = await _other(broker)
            assert await live.offer_due(router(), "main", "t1") == 1
            await ex.tick()
        else:
            ex.runs[("main", "t1")].next_check = None
            await ex.pump()
    assert {(call.args[0].model, call.args[0].idempotency_key) for call in broker.submit.await_args_list} == {
        (ASTRA, "office:main:t1:1")}
    assert [r.model for r in broker.submitted] == [ASTRA]


CONFLICT = "idempotency_key already used with a different payload"


@pytest.mark.parametrize(("status", "detail", "conflict"), [
    (409, CONFLICT, True), (409, CONFLICT + ".", False), (409, "project_workspace_busy", False),
    (409, {"error": CONFLICT}, False), (403, CONFLICT, False), (409, None, False)])
async def test_http_requires_exact_key_conflict(sqlite_db, status, detail, conflict) -> None:
    def answer(req: httpx.Request) -> httpx.Response:
        assert b"conflicts" not in req.content and b"historical" not in req.content
        if detail is None:
            return httpx.Response(status, text=CONFLICT)
        return httpx.Response(status, json={"detail": detail})

    client = HttpBrokerJobs("http://broker.test", "k", transport=httpx.MockTransport(answer))
    with pytest.raises(BrokerRefused) as refused:
        await client.submit(BrokerRunRequest("agent:codex", "acc", "office", "t1", "do it", "k",
                                             conflicts=[{"request": "historical"}]))
    assert refused.value.key_conflict is conflict


async def test_recovery_keeps_first_and_limits_conflict_probes() -> None:
    broker = FakeBroker()
    run = ActiveRun("main", "t1", 3, 0, key="k")
    first = req = BrokerRunRequest("agent:codex", "acc", "office", "t1", "historical", "k")
    for n in range(10):
        prior = Submission("submitting", "k", None, None, changed=True, request=req)
        req = _replacement(BrokerRunRequest("agent:codex", "acc", "office", "t1", str(n), "k"), prior)
    assert len(req.conflicts) == 4 and "historical" not in repr(req)
    broker.submit = AsyncMock(side_effect=BrokerRefused("busy", key_conflict=True))
    for run.checks in (0, 1):
        with pytest.raises(BrokerRefused):
            await submit_keyed(broker, run, req)
    sent = [call.args[0].prompt for call in broker.submit.await_args_list]
    assert sent == ["9", "historical", "8", "9", "7", "6"]
    broker = FakeBroker()
    await broker.submit(first)
    run.checks = 0
    assert await submit_keyed(broker, run, req) == 101
    assert broker.submitted == [first] and run.stale == "card_changed"


@pytest.mark.parametrize("scenario", ["missing", "old_pick", "no_catalog", "denied", "conflict", "saved"])
async def test_legacy_order_reselects_only_when_rebuilding(
        sqlite_db, env, monkeypatch, scenario) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.catalog, broker.refuse_submit = CATALOG, "unavailable"
    await _start(sqlite_db, broker, monkeypatch, field=None if scenario == "saved" else "title")
    await _crash(sqlite_db)
    await _reopen(sqlite_db)
    key = "office:main:t1:1"
    async with sqlite_db() as db:
        stored = await db.get(OfficeBrokerRunRow, key)
        old = {**stored.request, "model": "gpt-6.1-sol", "prompt": "original request"}
        stored.request = old if scenario == "saved" else None
        for event in await db.scalars(select(RoomTaskEventRow)):
            mark = (event.data or {}).get("broker_run")
            if mark and mark["key"] == key:
                fields = {k: v for k, v in mark.items() if k != "model"}
                if scenario != "missing":
                    fields["model"] = {"launched": old["model"]}
                event.data = {**event.data, "broker_run": fields}
        await db.commit()
    broker.refuse_submit = None
    if scenario == "conflict":
        await broker.submit(BrokerRunRequest(**old))
    if scenario == "denied":
        broker.forbidden_models = {ASTRA}
    if scenario in ("no_catalog", "saved"):
        broker.catalog = None
    broker.submit = AsyncMock(wraps=broker.submit)
    ex = await _other(broker)
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    if scenario == "no_catalog":
        broker.submit.assert_not_awaited()
        assert (await _task(sqlite_db)).status == "open"
    elif scenario == "saved":
        broker.submit.assert_awaited_once_with(BrokerRunRequest(**old))
    else:
        if scenario in ("denied", "conflict"):
            ex.runs[("main", "t1")].next_check = None
            await ex.pump()
            assert len(broker.submitted) == int(scenario == "conflict")
        else:
            assert [r.model for r in broker.submitted] == [ASTRA]
        assert {(c.args[0].model, c.args[0].idempotency_key)
                for c in broker.submit.await_args_list} == {(ASTRA, key)}
    async with sqlite_db() as db:
        assert (await db.get(OfficeBrokerRunRow, key)).finished_at is None


@pytest.mark.parametrize("case", ["before_post", "accepted", "pm", "takeover", "denied", "no_catalog"])
async def test_weak_saved_request_needs_proof_before_replay(
        sqlite_db, env, chosen, monkeypatch, case) -> None:  # noqa: F811
    if case == "pm":
        chosen("opus", "astra")
    broker = FakeBroker()
    broker.catalog, broker.refuse_submit = CATALOG, "unavailable"
    await _start(sqlite_db, broker, monkeypatch, field=None if case == "pm" else "title")
    await _crash(sqlite_db)
    key = "office:main:t1:1"
    async with sqlite_db() as db:
        row = await db.get(OfficeBrokerRunRow, key)
        row.request = {**row.request, "model": "gpt-6.1-sol"}
        old = BrokerRunRequest(**row.request)
        await db.commit()
    broker.refuse_submit = None
    if case == "accepted":
        await broker.submit(old)
    if case == "denied":
        broker.forbidden_models = {ASTRA}
    if case == "no_catalog":
        broker.catalog = ()
    broker.submit = AsyncMock(wraps=broker.submit)
    if case == "takeover":
        ex = await _other(broker)
        await ex.pump()
        broker.submit.assert_not_awaited()
        assert (await _task(sqlite_db)).status == "open"
    else:
        await _reopen(sqlite_db)
        ex = await _other(broker)
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    calls = [c.args[0] for c in broker.submit.await_args_list]
    assert all(r.idempotency_key == key for r in calls)
    if case == "accepted":
        assert [r.model for r in calls] == [ASTRA, old.model]
        assert calls[-1] == old and broker.submitted == [old]
        assert ex.runs[("main", "t1")].run_id == 101
    elif case in ("denied", "no_catalog"):
        assert [r.model for r in calls] == ([ASTRA] if case == "denied" else [])
        assert not broker.submitted and (await _task(sqlite_db)).status == "open"
    else:
        assert [r.model for r in calls] == [ASTRA] and broker.submitted == calls


async def test_same_key_is_recovered_after_catalog_loss(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    broker = FakeBroker()
    broker.catalog, broker.lose_answer = CATALOG, True
    await _start(sqlite_db, broker, monkeypatch)
    await _crash(sqlite_db)
    await _reopen(sqlite_db)
    broker.catalog, broker.lose_answer = None, False
    ex = await _other(broker)
    assert await live.offer_due(router(), "main", "t1") == 1
    await ex.tick()
    assert ex.runs[("main", "t1")].run_id == 101
    assert [r.model for r in broker.submitted] == [ASTRA]
