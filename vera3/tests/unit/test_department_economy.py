"""Economy mode of scheduled duties: server reads, unchanged hours without a model, one extra round."""
from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard.console import studio_broker
from dashboard.console.department import (
    api,
    decision,
    documents,
    economy,
    factories,
    routing,
    store,
    worker,
)
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import select
from studio_kit import FakeBroker, install_staff, patch_broker
from vera_shared.db.models_department import DepartmentPrefetchRow

pytestmark = pytest.mark.asyncio
AGENT = "staff-atlas"
DUTY = {"title": "Отчёт", "prompt": "Отчёт по Офису", "priority": 100, "rev": 0, "source": "schedule",
        "kind": "daily", "time": "12:00", "enabled": True, "agent": AGENT}
READ = {"tool": "knowledge.read", "args": {"id": "notes"}}
LIST = {"tool": "knowledge.list", "args": {}}
TOOLS = ["knowledge.read", "knowledge.list", "knowledge.save"]


@pytest_asyncio.fixture
async def broker(sqlite_db, monkeypatch):
    await install_staff()
    fake = FakeBroker()
    patch_broker(monkeypatch, fake)
    answers = {}

    async def result(job, *, cancel=False):
        return {"agent": fake.calls[job - 1][0]["agent_def_id"], "status": "done",
                "text": json.dumps(answers.get(job, {"answer": "Готово"}), ensure_ascii=False)}
    monkeypatch.setattr(studio_broker, "job_detail", result)
    await documents.save("notes", documents.Edit(title="Заметки", text="Очередь пуста", rev=0))
    await api.save_duty("report", api.Duty(**DUTY))
    return fake, answers


async def seen() -> list[str]:
    async with st._use() as s:
        return list(await s.scalars(select(DepartmentPrefetchRow.id)))


async def grant(prefetch: list[dict] | None, rev: int = 0) -> st.Row:
    items = None if prefetch is None else [decision.Action(**p) for p in prefetch]
    return await api.save_grants(AGENT, api.Grants(rev=rev, tools=TOOLS, documents=["notes"], prefetch=items))


async def fire() -> st.Row:
    """One scheduled run of the duty, driven to its end."""
    duty = await st.require(routing.DUTY, "report")
    due = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    await st.put(routing.DUTY, "report", {**duty, "next": due})
    for _ in range(8):
        await worker.tick(schedule=True)
    return sorted(await store.rows(), key=lambda r: r["created"])[-1]


async def test_scheduled_reports_do_not_read_the_same_sources_twice(broker, monkeypatch):
    fake, _ = broker
    reads = [{"tool": "office.activity"}, {"tool": "office.sla", "args": {"days": 7}}]
    await api.save_grants(AGENT, api.Grants(rev=0, tools=[i["tool"] for i in reads],
                                           documents=[], prefetch=[decision.Action(**i) for i in reads]))
    seen_sources = []
    original = decision.engine.sources.collect

    async def capture(keys):
        seen_sources.append(keys)
        return await original(keys)

    monkeypatch.setattr(decision.engine.sources, "collect", capture)
    event = await fire()
    assert event["state"] == "done" and len(fake.calls) == 1
    assert seen_sources == [["queue"]]
    payload, _ = json.JSONDecoder().raw_decode(fake.calls[0][1].split("\n", 1)[1])
    assert payload["history"] == event["actions"]
    assert decision._included_sources(event) == {"activity", "sla"}
    assert not decision._included_sources({**event, "economy": False})
    activity, sla = event["actions"]
    for change in ({"prefetch": False}, {"status": "failed"}, {"result": {}}):
        assert not decision._included_sources({**event, "actions": [{**a, **change} for a in (activity, sla)]})
    assert not decision._included_sources({**event, "actions": [{**sla, "args": {"days": 1}}]})


async def test_reads_run_before_the_first_and_only_model_call(broker):
    fake, _ = broker
    await grant([READ, LIST])
    event = await fire()
    assert event["state"] == "done" and event["economy"] and event["answer"] == "Готово"
    assert [(a["tool"], a["status"], a["prefetch"]) for a in event["actions"]] == [
        ("knowledge.read", "done", True), ("knowledge.list", "done", True)]
    assert event["actions"][0]["result"]["text"] == "Очередь пуста"
    assert len(fake.calls) == 1
    prompt = fake.calls[0][1]
    assert '"prefetch": true' in prompt and '"tool": "knowledge.list"' in prompt
    assert "один дополнительный круг" not in prompt
    assert await st.used_today(AGENT) == 1


async def test_unchanged_hour_skips_the_model_and_the_limit(broker):
    fake, _ = broker
    await grant([READ])
    first = await fire()
    assert len(fake.calls) == 1
    policy = await st.policy(AGENT)
    await st.put("policy", AGENT, {**policy, "limit": 1})  # the slot is already used
    same = await fire()
    assert same["id"] != first["id"]
    assert same["state"] == "done" and same["unchanged"] and same["same_as"] == first["id"]
    assert same["answer"] == economy.UNCHANGED and not same["jobs"]
    assert len(fake.calls) == 1 and await st.used_today(AGENT) == 1
    await documents.save("notes", documents.Edit(title="Заметки", text="Две задачи ждут", rev=1))
    await st.put("policy", AGENT, {**policy, "limit": None})
    changed = await fire()
    assert changed["state"] == "done" and not changed.get("unchanged")
    assert len(fake.calls) == 2 and "Две задачи ждут" in fake.calls[1][1]


async def test_failed_model_run_does_not_mark_data_as_seen(broker, monkeypatch):
    fake, _ = broker
    await grant([READ])
    answering = studio_broker.job_detail

    async def failed(job, *, cancel=False):
        return {"agent": AGENT, "status": "error", "error_code": "cli_failed"}
    monkeypatch.setattr(studio_broker, "job_detail", failed)
    assert (await fire())["state"] == "failed"
    assert not await seen()
    monkeypatch.setattr(studio_broker, "job_detail", answering)
    assert (await fire())["state"] == "done" and len(fake.calls) == 2


async def test_fingerprint_ignores_time_and_age():
    def row(result: dict) -> st.Row:
        return {"agent": AGENT, "version": 1, "policy_rev": 0, "grant_rev": 1, "prompt": "p",
                "actions": [{"tool": "office.executors", "args": {}, "status": "done",
                             "result": result, "prefetch": True},
                            {"tool": "knowledge.list", "args": {}, "status": "done", "result": {"x": 1}}]}
    early = {"at": "2026-12-22T01:00:00+00:00", "age_s": 30, "items": [
        {"title": "Задача", "state": "busy", "updated_at": "2026-12-22T00:59:00", "minutes_ago": 3,
         "note": "2026-12-22 00:58"}]}
    late = {"at": "2026-12-22T02:00:00+00:00", "age_s": 3630, "items": [
        {"title": "Задача", "state": "busy", "updated_at": "2026-12-22T01:59:00", "minutes_ago": 63,
         "note": "2026-12-22 01:58"}]}
    assert economy.fingerprint(row(early), []) == economy.fingerprint(row(late), [])
    moved = {**late, "items": [{**late["items"][0], "state": "blocked"}]}
    assert economy.fingerprint(row(early), []) != economy.fingerprint(row(moved), [])
    assert economy.fingerprint(row(early), []) != economy.fingerprint(row(early), [{"id": "d", "rev": 2}])


async def test_one_extra_round_then_answer(broker):
    fake, answers = broker
    await grant([READ])
    answers[1] = {"actions": [LIST]}
    event = await fire()
    assert event["state"] == "done" and len(fake.calls) == 2
    assert [a.get("prefetch", False) for a in event["actions"]] == [True, False]
    assert '"tools": []' not in fake.calls[1][1]
    # Everything up to the end of the first history is repeated byte for byte, so the provider can cache it.
    first, second = fake.calls[0][1], fake.calls[1][1]
    shared = first[:first.index('], "tools": ')]
    assert "Очередь пуста" in shared and second.startswith(shared)


async def test_multiple_extra_rounds_are_allowed(broker):
    fake, answers = broker
    await grant([READ])
    answers.update({1: {"actions": [LIST]}, 2: {"actions": [LIST]}})
    event = await fire()
    assert event["state"] == "done"
    assert len(fake.calls) == 3 and len(event["actions"]) == 3


async def test_writes_are_refused_by_flag_not_by_name(broker, monkeypatch):
    fake, _ = broker
    write = {"tool": "knowledge.save", "args": {"id": "notes", "rev": 1, "title": "x", "text": "y"}}
    with pytest.raises(HTTPException) as refused:
        await grant([write])
    assert refused.value.status_code == 409
    async with client(console_app()) as c:
        body = {"rev": 0, "tools": TOOLS, "documents": ["notes"], "prefetch": [write]}
        assert (await c.post("/console/api/department/grants/" + AGENT, json=body)).status_code == 409
    plain = factories._TOOLS["knowledge.list"]
    flagged = dataclasses.replace(plain, write=True)
    monkeypatch.setitem(factories._TOOLS, "knowledge.list", flagged)
    with pytest.raises(HTTPException) as refused:
        await grant([LIST])
    assert refused.value.status_code == 409
    monkeypatch.setitem(factories._TOOLS, "knowledge.list", plain)
    await grant([LIST])
    # The flag changes after saving: the run checks it again and executes nothing.
    monkeypatch.setitem(factories._TOOLS, "knowledge.list", flagged)
    event = await fire()
    assert event["state"] == "failed" and "записи" in event["error"]
    assert not event["actions"] and not fake.calls
    assert (await documents.context(["notes"]))[0]["rev"] == 1


async def test_agent_without_list_keeps_the_old_loop(broker):
    fake, answers = broker
    await grant(None)
    answers[1] = {"actions": [READ]}
    first = await fire()
    assert "economy" not in first and "fingerprint" not in first
    assert first["state"] == "done" and len(fake.calls) == 2
    assert "prefetch" not in first["actions"][0]
    assert '"prefetch"' not in fake.calls[0][1] and '"economy"' not in fake.calls[0][1]
    second = await fire()
    # Same data an hour later: without a list the model is still asked.
    assert second["state"] == "done" and len(fake.calls) == 3 and not await seen()


async def test_form_without_list_keeps_it_and_tool_removal_drops_it(broker):
    saved = await grant([READ, LIST])
    kept = await grant(None, rev=saved["rev"])
    assert kept["prefetch"] == [READ, LIST]
    narrowed = await api.save_grants(AGENT, api.Grants(rev=kept["rev"], tools=["knowledge.list"],
                                                       documents=["notes"]))
    assert narrowed["prefetch"] == [LIST]
    off = await grant([], rev=narrowed["rev"])
    assert "prefetch" not in off
    assert "economy" not in (await fire())


async def test_prefetch_has_no_twelve_read_cap(broker):
    await grant([READ] * 13)
    event = await fire()
    assert event["state"] == "done" and len(event["actions"]) == 13
