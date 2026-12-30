"""Real dashboard, rules, scheduling, SQLite and tools. Only the remote LLM is replaced."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from console_kit import client, console_app
from dashboard.console import studio_broker
from dashboard.console.department import (
    api,
    documents,
    factories,
    routing,
    sending,
    store,
    worker,
)
from dashboard.console.studio_team import scheduler
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from studio_kit import FakeBroker, install_staff, patch_broker
from vera_shared.db.models_room import RoomTaskEventRow

pytestmark = pytest.mark.asyncio
BASE = "/console/api/department"
DUTY = {"title": "Проверка", "prompt": "Сделай отчёт", "priority": 100, "rev": 0,
        "source": "office", "kind": "blocked", "enabled": True, "agent": "staff-iris"}
EVENT = {"source": "office", "kind": "blocked", "external_id": "e1", "payload": {"conversation_id": "t1"}}


@pytest_asyncio.fixture
async def broker(sqlite_db, monkeypatch):
    await install_staff()
    fake = FakeBroker()
    patch_broker(monkeypatch, fake)
    answers = {}

    async def result(job, *, cancel=False):
        if cancel:
            fake.cancelled.append(job)
        return {"agent": fake.calls[job - 1][0]["agent_def_id"], "status": "done",
                "text": json.dumps(answers.get(job, {"answer": "Готово"}), ensure_ascii=False)}
    monkeypatch.setattr(studio_broker, "job_detail", result)
    return fake, answers


async def test_department_owner_access(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.get(BASE)).status_code == 401
        assert (await c.get(BASE + "/events/id")).status_code == 401
    async with client(app) as c:
        for path in ["events", "manual", "events/id/stop", "events/id/retry", "grants/iris", "duties/r1"]:
            assert (await c.post(BASE + "/" + path, json={}, headers={"origin": "https://elsewhere.test"})).status_code == 403
        assert (await c.post(BASE + "/events", json={**EVENT, "source": "owner"})).status_code == 422


async def test_route_retry_and_concurrent_dedup(broker):
    fake, _ = broker
    async with client(console_app()) as c:
        e = (await c.post(BASE + "/events", json=EVENT)).json()
        assert e["state"] == "unmatched"
        assert not fake.calls
        for key, agent, priority in [("z", "staff-iris", 1), ("a", "staff-atlas", 1), ("b", "staff-luna", 2)]:
            assert (await c.post(BASE + "/duties/" + key, json={**DUTY, "agent": agent, "priority": priority})).is_success
        assert (await c.post(BASE + "/duties/a", json=DUTY)).status_code == 409
        url = BASE + "/events/" + e["id"]
        ready = (await c.post(url + "/retry")).json()
        assert ready["agent"] == "staff-atlas"
        assert (await c.post(url + "/retry")).status_code == 409
        assert (await c.post(BASE + "/events", json={**EVENT, "payload": {}})).status_code == 409
        assert (await c.post(BASE + "/events", json=EVENT)).json()["id"] == e["id"]
        await asyncio.gather(worker.tick(schedule=False), worker.tick(schedule=False))
        assert len(fake.calls) == 1
        await worker.tick(schedule=False)
        assert (await c.get(url)).json()["state"] == "done"
        assert len((await c.get(BASE)).json()["events"]) == 1


async def test_source_rule_model_write_and_followup(broker, sqlite_db, monkeypatch):
    fake, answers = broker
    monkeypatch.setenv("OFFICE_ROOM", "main")
    await documents.save("notes", documents.Edit(title="Заметки", text="Контекст для отчёта", rev=0))
    await api.save_grants(DUTY["agent"], api.Grants(rev=0, tools=["knowledge.save"], documents=["notes"]))
    await api.save_duty("report", api.Duty(**DUTY))
    async with sqlite_db() as db:
        db.add(RoomTaskEventRow(room="main", task_id="ticket", kind="blocked",
                                 at=datetime.now(UTC).replace(tzinfo=None), text="Сбой проверки"))
    answers[1] = {"actions": [{"tool": "knowledge.save", "args":
                   {"id": "notes", "rev": 1, "title": "Заметки", "text": "Исправлено"}}]}
    for _ in range(4):
        await scheduler.tick(schedule=False)
    assert len(fake.calls) == 2
    assert "Контекст для отчёта" in fake.calls[0][1] and "Сбой проверки" in fake.calls[0][1]
    assert "office.create_task" not in fake.calls[0][1]
    assert "Исправлено" in fake.calls[1][1]
    assert (await documents.context(["notes"]))[0]["rev"] == 2
    info = await api.department()
    assert len(info["events"]) == 1
    e = await api.event_detail(info["events"][0]["id"])
    assert e["state"] == "done" and e["answer"] == "Готово"
    assert e["actions"][0]["result"]["rev"] == 2
    assert [x["stage"] for x in e["trace"]][:3] == ["event", "factory", "route"]
    assert await st.used_today(DUTY["agent"]) == 2


async def test_revoke_while_model_runs(broker):
    _, answers = broker
    answers[1] = {"actions": [{"tool": "knowledge.save", "args":
                   {"id": "new", "rev": 0, "title": "Title", "text": "Text"}}]}
    await api.save_grants(DUTY["agent"], api.Grants(rev=0, tools=["knowledge.save"], documents=[]))
    await api.save_duty("act", api.Duty(**DUTY))
    e = await api.receive(api.Incoming(**EVENT))
    await worker.tick(schedule=False)
    await api.save_grants(DUTY["agent"], api.Grants(rev=1, tools=[], documents=[]))
    await worker.tick(schedule=False)
    assert (await api.event_detail(e["id"]))["state"] == "failed"
    assert not await st.rows("document")


async def test_plan_targets_only_its_agent_and_fires_once(broker):
    fake, _ = broker
    for i, (agent, audience) in enumerate([("staff-iris", "shared"), ("staff-atlas", "dot")]):
        key = f"t{i}"
        data = {**DUTY, "source": "schedule", "kind": "daily", "time": "12:30", "agent": agent,
                "audience": audience}
        d = await api.save_duty(key, api.Duty(**data))
        assert datetime.fromisoformat(d["next"]).hour == 5
        before = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()
        await st.put(routing.DUTY, key, {**d, "next": before})
        saved = await api.save_duty(key, api.Duty(**{**data, "rev": d["rev"]}))
        assert saved["next"] == before and saved["audience"] == audience
    await scheduler.tick(schedule=False)
    assert not fake.calls
    await scheduler.tick(schedule=True)
    await scheduler.tick(schedule=True)
    assert sorted(a["agent_def_id"] for a, _ in fake.calls) == ["staff-atlas", "staff-iris"]
    assert len(await store.rows()) == 2
    receipts = await st.scheduled_duty_runs(["t0", "t1"])
    assert receipts.keys() == {"t0", "t1"}
    assert all(r["started_at"] for r in receipts.values())


async def test_stop_and_manual(broker):
    fake, _ = broker
    body = api.Manual(agent="staff-iris", prompt="Проверь", version=1, priority="batch", request_id="manual")
    first = await api.manual(body)
    await worker.tick(schedule=False)
    assert (await api.stop_event(first["id"]))["state"] == "cancelled"
    await worker.tick(schedule=False)
    assert fake.cancelled == [1]
    with pytest.raises(HTTPException):
        await api.stop_event(first["id"])


async def test_conversation_memory_and_ignored_legacy_limit(broker):
    fake, _ = broker
    await api.save_duty("d", api.Duty(**DUTY))
    for i in range(3):
        await api.receive(api.Incoming(**{**EVENT, "external_id": str(i),
                          "payload": {"conversation_id": "t1" if i < 2 else "t2"}}))
        await worker.tick(schedule=False)
        await worker.tick(schedule=False)
    assert "Готово" in fake.calls[1][1]
    assert "Готово" not in fake.calls[2][1]
    p = await st.policy("staff-iris")
    await st.put("policy", p["id"], {**p, "limit": 3})
    last = await api.receive(api.Incoming(**{**EVENT, "external_id": "last"}))
    await worker.tick(schedule=False)
    await worker.tick(schedule=False)
    assert not (await api.event_detail(last["id"])).get("error")
    assert len(fake.calls) == 4  # a saved daily limit of the profile no longer stops the call


async def test_matching_nested_conditions_before_priority(broker):
    await api.save_duty("fallback", api.Duty(**DUTY))
    high = {**DUTY, "priority": 0, "agent": "staff-atlas", "match": {"task": {"priority": 1}}}
    await api.save_duty("rush", api.Duty(**high))
    for i, value in enumerate([1, True, "1", 2]):
        event = await api.receive(api.Incoming(**{**EVENT, "payload": {"task": {"priority": value, "id": i}},
                                                    "external_id": str(i)}))
        assert event["agent"] == ("staff-atlas" if not i else "staff-iris")


async def test_revocation_during_model_lookup(broker):
    fake, _ = broker
    await api.save_duty("duty", api.Duty(**DUTY))
    e = await api.receive(api.Incoming(**EVENT))
    hold = fake.hold_model = asyncio.Event()
    running = asyncio.create_task(worker.tick(schedule=False))
    await asyncio.wait_for(fake.waiting.wait(), 5)
    await api.save_duty("duty", api.Duty(**{**DUTY, "rev": 1, "enabled": False}))
    hold.set()
    await running
    assert fake.calls == []
    assert (await api.event_detail(e["id"]))["state"] == "failed"


async def test_invalid_second_action_does_not_write_first(broker):
    _, answers = broker
    await api.save_grants(DUTY["agent"], api.Grants(rev=0, tools=["knowledge.save"], documents=[]))
    await api.save_duty("duty", api.Duty(**DUTY))
    e = await api.receive(api.Incoming(**EVENT))
    answers[1] = {"actions": [{"tool": "knowledge.save", "args":
                   {"id": "new", "rev": 0, "title": "Title", "text": "Text"}}, {"tool": "office.queue"}]}
    await worker.tick(schedule=False)
    await worker.tick(schedule=False)
    assert (await api.event_detail(e["id"]))["state"] == "failed"
    assert not await st.rows("document")


async def test_conversation_serializes_events_while_other_agents_work(broker):
    fake, _ = broker
    await api.save_duty("duty", api.Duty(**DUTY))
    await api.save_duty("second", api.Duty(**{**DUTY, "kind": "custom", "agent": "staff-luna"}))
    for index, kind in enumerate(["blocked", "blocked", "custom"]):
        await api.receive(api.Incoming(**{**EVENT, "kind": kind, "external_id": str(index)}))
    await worker.tick(schedule=False)
    assert {a["agent_def_id"] for a, _ in fake.calls} == {"staff-iris", "staff-luna"}
    assert len(fake.calls) == 2
    await worker.tick(schedule=False)
    await worker.tick(schedule=False)
    assert len(fake.calls) == 3 and "Готово" in fake.calls[-1][1]


async def test_unconfirmed_write_is_not_replayed(broker):
    fake, _ = broker
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))
    row = await store.require(event["id"])
    row.update(state="executing", actions=[{"tool": "office.create_task", "status": "executing"}],
               at=(datetime.now(UTC) - timedelta(minutes=4)).isoformat())
    await store.save(row)
    await worker.tick(schedule=False)
    await worker.tick(schedule=False)
    result = await api.event_detail(row["id"])
    assert result["state"] == "failed" and result["actions"][0]["status"] == "unconfirmed"
    assert not fake.calls


async def test_repeat_read_after_write_uses_new_text(broker):
    fake, answers = broker
    await documents.save("notes", documents.Edit(title="Заметки", text="Текст", rev=0))
    await api.save_grants(DUTY["agent"], api.Grants(
        rev=0, tools=["knowledge.read", "knowledge.save"], documents=["notes"]))
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))
    read = {"tool": "knowledge.read", "args": {"id": "notes"}}
    write = {"tool": "knowledge.save", "args": {"id": "notes", "rev": 1, "title": "Заметки", "text": "Новый"}}
    answers[1] = {"actions": [read, write, read]}
    for _ in range(4):
        await worker.tick(schedule=False)
    result = await api.event_detail(event["id"])
    assert result["state"] == "done" and len(fake.calls) == 2
    assert [a["result"]["rev"] for a in result["actions"]] == [1, 2, 2]


async def test_rejected_reply_is_asked_again_without_side_effects(broker):
    fake, answers = broker
    await api.save_grants(DUTY["agent"], api.Grants(rev=0, tools=["knowledge.save"], documents=[]))
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))
    write = {"tool": "knowledge.save", "args": {"id": "new", "rev": 0, "title": "Итог", "text": "Текст"}}
    answers.update({1: "просто текст", 2: {"actions": [write, {"tool": "knowledge.save", "args": {"id": "x"}}]},
                    3: {"actions": [write]}})
    for _ in range(5):
        await worker.tick(schedule=False)
    assert not await st.rows("document")
    assert "вне формата" in fake.calls[1][1] and "Проверьте аргументы" in fake.calls[2][1]
    for _ in range(4):
        await worker.tick(schedule=False)
    result = await api.event_detail(event["id"])
    assert result["state"] == "done" and len(fake.calls) == 4
    assert "Прошлый ответ не принят" not in fake.calls[3][1]
    assert [d["rev"] for d in await st.rows("document")] == [1]


async def test_reply_that_stays_invalid_fails_after_repairs(broker):
    fake, answers = broker
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))
    answers.update(dict.fromkeys(range(1, 9), "просто текст"))
    for _ in range(10):
        await worker.tick(schedule=False)
    result = await api.event_detail(event["id"])
    assert result["state"] == "failed" and "вне формата" in result["error"]
    assert len(fake.calls) == 1 + worker.REPAIRS


async def test_failed_read_returns_to_agent(broker):
    fake, answers = broker
    await api.save_grants(DUTY["agent"], api.Grants(rev=0, tools=["vera.event"], documents=[]))
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))
    answers[1] = {"actions": [{"tool": "vera.event", "args": {"event_id": 404}}]}
    for _ in range(4):
        await worker.tick(schedule=False)
    result = await api.event_detail(event["id"])
    assert result["state"] == "done" and result["actions"][0]["status"] == "failed"
    assert "Событие не найдено" in fake.calls[1][1]


@pytest.mark.parametrize(("code", "shown"), [
    ("quota_exhausted", "Лимит подписки"), ("cli_failed", "(cli_failed)"), (None, "Брокер не завершил запрос")])
async def test_broker_failure_shows_reason(broker, monkeypatch, code, shown):
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))

    async def failed(job, *, cancel=False):
        return {"agent": "staff-iris", "status": "error", "error_code": code}
    monkeypatch.setattr(studio_broker, "job_detail", failed)
    await worker.tick(schedule=False)
    await worker.tick(schedule=False)
    result = await api.event_detail(event["id"])
    assert result["state"] == "failed" and shown in result["error"]


@pytest.mark.parametrize(("crashes", "state", "code"), [
    (1, "done", "cli_error"), (1, "done", "sandbox_unavailable"), (worker.REPAIRS + 1, "failed", "cli_error")])
async def test_crashed_model_process_repeats_only_the_turn(broker, monkeypatch, crashes, state, code):
    fake, answers = broker
    await api.save_grants(DUTY["agent"], api.Grants(rev=0, tools=["knowledge.save"], documents=[]))
    await api.save_duty("duty", api.Duty(**DUTY))
    event = await api.receive(api.Incoming(**EVENT))
    answers[1] = {"actions": [{"tool": "knowledge.save",
                               "args": {"id": "new", "rev": 0, "title": "Итог", "text": "Текст"}}]}
    detail, lost = studio_broker.job_detail, []

    async def crashed(job, *, cancel=False):
        if len(fake.calls) > 1 and len(lost) < crashes:
            lost.append(job)
            return {"agent": "staff-iris", "status": "error", "error_code": code}
        return await detail(job, cancel=cancel)
    monkeypatch.setattr(studio_broker, "job_detail", crashed)
    monkeypatch.setattr(sending, "PAUSE", -1)
    for _ in range(12):
        await worker.tick(schedule=False)
    result = await api.event_detail(event["id"])
    assert result["state"] == state and len(fake.calls) == 1 + min(crashes + 1, 1 + worker.REPAIRS)
    assert [d["rev"] for d in await st.rows("document")] == [1]


async def test_wrong_caption_is_corrected_before_anything_is_ordered():
    with pytest.raises(HTTPException) as error:
        factories.validate("editor.text_photo", {"target": "owner", "caption": "[a](https://openai.com/a)" + "б" * 1024})
    assert error.value.status_code == 422 and "сейчас 1025" in error.value.detail
