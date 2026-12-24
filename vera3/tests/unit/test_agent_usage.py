"""Usage receipts, exact linkage, partial coverage, owner boundary and Office work time."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import agent_usage as accounting
from dashboard.console import studio_broker
from dashboard.console.studio_team import scheduler
from server_dispatcher.queue_client import QueueClient
from sqlalchemy import insert, select
from vera_shared.db.models import UsageLogRow
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.llm.usage_receipts import save_receipt
from vera_shared.office.executors.broker_runs import ActiveRun
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
URL = "/console/api/agent-usage"


async def test_multiple_turns_and_replayed_usage():
    run = ActiveRun("main", "work", 1, 22)
    run.add_usage(3, {"input_tokens": 20, "output_tokens": 2})
    run.add_usage(3, {"input_tokens": 20, "output_tokens": 2})
    run.add_usage(4, {"input_tokens": 10, "output_tokens": 3, "cache_read_tokens": 5})
    assert run.usage == {"tokens_in": 30, "tokens_out": 5, "cache_read_tokens": 5}


async def test_link_only_verified_event_jobs(sqlite_db):
    async with sqlite_db() as db:
        db.add(InboxItemRow(source_kind="event", source_ref="27", task_id="linked"))
        for operation in ("triage", "media_vision"):
            db.add(
                UsageLogRow(
                    provider="api",
                    model="x",
                    capability="chat:fast",
                    event_id=27,
                    workflow=operation,
                    cost_usd=0.02,
                    created_at=utc_naive_now(),
                )
            )
    rows = {r["operation"]: r for r in (await accounting.agent_usage(1, 0))["rows"]}
    assert rows["media_vision"]["task"] == "linked" and not rows["triage"]["task"]


@pytest.mark.parametrize(
    "provider_ms,run_ms,expected",
    [(None, 350, 350), (0, 350, 0), (4, 350, 4), (None, -1, None), (None, True, None)],
)
async def test_subscription_job_time_excludes_queue_wait(sqlite_db, provider_ms, run_ms, expected):
    data = {"latency_ms": provider_ms, "run_ms": run_ms, "queued_ms": 520}
    receipt = QueueClient._done(data, 999, 17).usage
    assert receipt["latency_ms"] == expected
    await save_receipt("server-dispatcher", 17, receipt, agent="D1", item=2)
    report = await accounting.agent_usage(7, 0)
    row, = report["rows"]
    assert row["timed"] == int(expected is not None)
    assert row["latency_ms"] == (expected or 0)
    assert not row["priced"] and not row["model"]


async def test_access_and_period(sqlite_db):
    async with client(console_app(), signed_in=False) as api:
        assert (await api.get(URL)).status_code == 401
    async with client(console_app()) as api:
        assert (await api.post(URL)).status_code == 405
        assert (await api.get(URL + "?days=31")).status_code == 422
        assert (await api.get(URL + "?offset_minutes=-721")).status_code == 422
        assert (await api.get(URL)).json()["rows"] == []


async def test_receipt_replay_cache_and_missing_cost(sqlite_db):
    data = {
        "text": "private",
        "model": "declared",
        "cost_usd": None,
        "tokens_in": 700,
        "cache_read_tokens": 400,
        "tokens_out": 50,
        "latency_ms": 81,
        "api_key": "private",
    }
    receipt = QueueClient._done(data, 100, 123).usage
    assert "private" not in str(receipt) and receipt["job_id"] == 123
    for job in [123, 123, 124]:
        await save_receipt("server-dispatcher", job, receipt, agent="D1", task_id="example", item=10)
    await save_receipt("office-run", 123, {"cost_usd": 0}, agent="runner", task_id="other")
    async with sqlite_db() as db:
        entries = (await db.scalars(select(UsageLogRow))).all()
        assert len(entries) == 3
        assert "private" not in str([e.meter for e in entries])
    async with client(console_app()) as api:
        response = await api.get(URL)
    assert "private" not in response.text and "declared" not in response.text
    assert "job:" not in response.text and "item" not in response.text
    rows = {r["agent"]: r for r in response.json()["rows"]}
    d1 = rows["D1"]
    assert d1["task"] == "example" and d1["operation"] == "server-dispatcher"
    assert d1["input"] == 1400 and d1["cache"] == 800 and d1["output"] == 100
    assert d1["repeats"] == 1 and d1["repeat_tokens"] == 750 and d1["latency_ms"] == 162
    assert not d1["model"] and d1["priced"] == 0 and d1["measured"] == 2
    assert rows["runner"]["priced"] == 0 and rows["runner"]["measured"] == 0


async def test_cache_coverage_excludes_unknown_and_partial_turns(sqlite_db):
    for i, cache in enumerate([None, 0, 80, True, 101, -1], start=1):
        await save_receipt("sample", i, {"tokens_in": 100, "tokens_out": 10, "cache_read_tokens": cache})
    await save_receipt("office-run", 1, {"tokens_in": 100, "tokens_out": 8, "cache_read_tokens": 30})
    rows = {r["operation"]: r for r in (await accounting.agent_usage(7, 0))["rows"]}
    row = rows["sample"]
    # 101 of 100 was counted apart from the input: it joins the sums, but the share stays unknown for it.
    assert (row["calls"], row["cached"], row["cache_hits"]) == (6, 3, 2)
    assert (row["input"], row["cache"]) == (701, 181)
    assert (row["cache_matched"], row["cache_input"]) == (80, 200)
    assert rows["office-run"]["cache"] == 30 and not rows["office-run"]["cache_input"]


async def test_claude_jobs_count_the_whole_input(sqlite_db):
    """The provider and the marks of the Broker pass through D1. The share is of the whole input."""
    job = {"provider": "claude-sub", "billing_type": "subscription", "tokens_in": 5000, "tokens_out": 10,
           "cache_read_tokens": 4000}
    whole = {**job, "cache_write_tokens": 1000, "cache_in_input": False}
    for number, data in enumerate([job, whole], start=1):
        await save_receipt("server-dispatcher", number, QueueClient._done(data, 5, number).usage, agent="D1", item=7)
    [row] = (await accounting.agent_usage(1, 0))["rows"]
    assert (row["input"], row["cache"], row["short"], row["billing"]) == (19000, 8000, 1, "subscription")
    assert (row["cache_matched"], row["cache_input"]) == (4000, 10000)
    assert (row["repeat_tokens"], row["repeat_short"]) == (10010, 0)


async def test_a_mixed_job_is_a_lower_bound_and_an_api_job_is_not(sqlite_db):
    job = {"tokens_in": 100, "tokens_out": 1, "cache_read_tokens": 300, "cache_in_input": None}
    await save_receipt("mixed", 1, {**job, "provider": "codex-sub"})
    await save_receipt("api", 2, {**job, "provider": "api", "cache_read_tokens": 30})
    rows = {r["operation"]: r for r in (await accounting.agent_usage(1, 0))["rows"]}
    assert (rows["mixed"]["input"], rows["mixed"]["short"]) == (300, 1)
    assert (rows["api"]["input"], rows["api"]["short"]) == (100, 0)


async def test_a_studio_step_keeps_the_mark_of_a_moved_job(sqlite_db, monkeypatch):
    """Codex, then Claude: 100 with 80 inside and 2 with 700 apart. The sum cannot be split any more."""
    reply = {"job_id": 5, "status": "done", "labels": {"source": studio_broker.SOURCE}, "provider": "claude-sub",
             "tokens_in": 102, "tokens_out": 1, "cache_read_tokens": 780, "cache_write_tokens": None,
             "cache_in_input": None}
    monkeypatch.setattr(studio_broker, "request", AsyncMock(return_value=reply))
    monkeypatch.setattr(scheduler.engine, "advance", AsyncMock())
    await scheduler.poll({"jobs": [5]})
    [row] = (await accounting.agent_usage(1, 0))["rows"]
    assert (row["operation"], row["input"], row["short"]) == ("vera-studio", 780, 1)


async def test_work_spans_local_midnight_and_excludes_waiting(sqlite_db, monkeypatch):
    now = datetime(2026, 12, 20, 18)
    monkeypatch.setattr(accounting, "utc_naive_now", lambda: now)
    async with sqlite_db() as db:
        for room in ["main", "private"]:
            db.add(
                RoomTaskRow(room=room, task_id="sample", title="private", created_by="test", updated_at=now)
            )
            for minutes, kind in [(100, "claimed"), (70, "paused"), (30, "resumed"), (10, "done")]:
                db.add(
                    RoomTaskEventRow(
                        room=room,
                        task_id="sample",
                        kind=kind,
                        text="private",
                        session="worker",
                        agent="bot",
                        at=now - timedelta(minutes=minutes),
                    )
                )
    body = await accounting.agent_usage(2, 420)
    rows = {r["day"]: r for r in body["rows"]}
    assert list(rows) == ["2026-12-20", "2026-12-21"]
    assert rows["2026-12-20"]["held_ms"] == 30 * 60000
    assert rows["2026-12-21"]["held_ms"] == 20 * 60000
    assert not any(row["work_ms"] for row in rows.values())  # no run was recorded
    assert "private" not in str(body)
    assert (await accounting.agent_usage(1, 420))["rows"] == [rows["2026-12-21"]]


async def test_legacy_unlinked_cost_and_distinct_operations(sqlite_db):
    async with sqlite_db() as db:
        for op in ["triage", "triage", "inbox-dispatch"]:
            db.add(
                UsageLogRow(
                    provider="api",
                    model="not-attested",
                    capability="chat:fast",
                    tokens_in=50,
                    tokens_out=2,
                    event_id=9,
                    workflow=op,
                    cost_usd=0,
                    created_at=utc_naive_now(),
                )
            )
    rows = {r["operation"]: r for r in (await accounting.agent_usage(7, 0))["rows"]}
    assert rows["triage"]["repeats"] == 1 and not rows["inbox-dispatch"]["repeats"]
    assert not any(r["priced"] or r["model"] or r["task"] for r in rows.values())


async def test_batch_boundary_preserves_receipts_and_lease(sqlite_db, monkeypatch):
    now = datetime(2026, 12, 20, 18)
    monkeypatch.setattr(accounting, "utc_naive_now", lambda: now)
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room="main", task_id="cross", title="sample", created_by="test",
                           updated_at=now, lease_until=now + timedelta(minutes=5)))
        await db.flush()
        await db.execute(insert(RoomTaskEventRow), [
            {"room": "main", "task_id": "cross", "agent": "bot", "kind": "claimed" if i == 0 else "heartbeat",
             "at": now - timedelta(seconds=2100 - i)} for i in range(2001)
        ])
        await db.execute(insert(UsageLogRow), [
            {"created_at": now, "workflow": "triage", "provider": "api", "model": "test",
             "capability": "chat", "event_id": i % 2000, "tokens_in": 1} for i in range(2001)
        ])
    rows = {r["operation"]: r for r in (await accounting.agent_usage(1, 0))["rows"]}
    assert rows["office-work"]["held_ms"] == 2100_000
    assert rows["triage"]["calls"] == 2001
    assert rows["triage"]["repeats"] == rows["triage"]["repeat_tokens"] == 1


async def test_group_billing_ignores_estimates_and_counts_actual_debits(sqlite_db):
    base = {"tokens_in": 11, "tokens_out": 4, "cost_usd": 20.0, "model_served": "same"}
    evidence = [
        {"key_tier": "paid"}, {"key_tier": "paid", "billed_usd": 0.031},
        {"provider": "claude-sub"}, {"billing_type": "subscription"},
        {"key_tier": "trial"}, {"key_tier": "free"}, {"billing_type": "api"},
        {"cost_usd": 0}, {"key_tier": "free", "billed_usd": 4},
    ]
    for index, extra in enumerate(evidence, 1):
        await save_receipt("triage", index, {**base, **extra}, item=2, task_id="same")
    result = await accounting.agent_usage(1, 420)
    rows = {row["billing"]: row for row in result["rows"]}
    assert len(result["rows"]) == 4
    assert {k: v["calls"] for k, v in rows.items()} == {"paid": 2, "free": 2, "subscription": 2, "unknown": 3}
    assert all(r["agent"] == "Разбор событий Веры" and r["input"] == 11 * r["calls"] for r in rows.values())
    paid = rows["paid"]
    assert paid["priced"] == paid["repeat_priced"] == 1
    assert paid["usd"] == paid["repeat_usd"] == 0.031
    assert sum(r["repeats"] for r in rows.values()) == 8
    for k in ("subscription", "unknown", "free"):
        assert rows[k]["priced"] == rows[k]["usd"] == rows[k]["repeat_usd"] == 0


async def test_legacy_provider_and_receipt_flag_are_not_proof_of_a_charge(sqlite_db):
    async with sqlite_db() as db:
        for op, provider in (("embed", "voyage"), ("triage", "codex-sub")):
            db.add(UsageLogRow(provider=provider, model="declared", capability="test", workflow=op,
                               cost_usd=12.3, meter={"priced": True}, tokens_in=10))
    rows = {r["operation"]: r for r in (await accounting.agent_usage(1, 0))["rows"]}
    assert rows["embed"]["agent"] == "Поисковый индекс Веры"
    assert rows["embed"]["billing"] == "unknown" and rows["triage"]["billing"] == "subscription"
    assert not any(r["usd"] or r["priced"] for r in rows.values())


@pytest.mark.parametrize("amount", [True, -1, "1", float("inf"), float("nan"), None, 0])
async def test_only_validated_broker_amounts_are_counted(sqlite_db, amount):
    receipt = QueueClient._done({"key_tier": "paid", "cost_usd": 2, "billed_usd": amount}, 999, 1).usage
    await save_receipt("server-dispatcher", 1, receipt, agent="D1")
    row, = (await accounting.agent_usage(1, 0))["rows"]
    assert row["billing"] == "paid" and row["usd"] == 0
    assert row["priced"] == int(amount == 0)


async def test_nominally_free_openrouter_key_may_serve_paid_routes(sqlite_db):
    await save_receipt("triage", 1, {"provider": "openrouter", "key_tier": "free", "cost_usd": 0.1})
    row, = (await accounting.agent_usage(1, 0))["rows"]
    assert row["billing"] == "unknown" and row["priced"] == row["usd"] == 0
