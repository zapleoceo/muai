"""Department adapters use the console session, real SQLite records and a local Broker stub."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app, seed_tasks
from dashboard.console import studio_broker
from dashboard.console.department import adapters, documents, economy, factories
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import select, update
from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubUpstreamRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow

pytestmark = pytest.mark.asyncio
URL = "/console/api/department/documents"
DOC = {"rev": 0, "title": " Шаблон ", "text": "План\n  * пункт  "}


async def test_owner_documents(sqlite_db):
    app = console_app()
    path = URL + "/doc-1"
    async with client(app, signed_in=False) as guest:
        assert (await guest.get(URL)).status_code == 401
        assert (await guest.post(path, json=DOC)).status_code == 401
    async with client(app) as owner:
        other = {"origin": "https://other.invalid"}
        assert (await owner.post(path, json=DOC, headers=other)).status_code == 403
        assert (await owner.get(URL)).json() == []
        for invalid in ({"rev": False}, {"title": "  "}, {"id": "x"}, {"text": 3}):
            assert (await owner.post(path, json={**DOC, **invalid})).status_code == 422
        row = (await owner.post(path, json=DOC)).json()
        assert set(row) == {"id", "rev", "title", "text", "at"}
        assert row["id"] == "doc-1" and row["rev"] == 1 and row["title"] == "Шаблон"
        assert row["text"] == DOC["text"]
        assert (await st.require("document", "doc-1")) == row
        assert (await owner.post(path, json=DOC)).status_code == 409
        responses = await asyncio.gather(*(
            owner.post(path, json={**DOC, "rev": 1, "text": text}) for text in ("A", "B")
        ))
        assert sorted(r.status_code for r in responses) == [200, 409]
        current = (await owner.get(URL)).json()
        assert current == [next(r.json() for r in responses if r.status_code == 200)]
        assert current[0]["rev"] == 2


async def test_scoped_documents(sqlite_db):
    args = {**DOC, "id": "report", "text": "token=abcdef123456"}
    call = factories.execute
    created = await call("knowledge.save", args, "action-a", document_ids=[])
    assert created == await call("knowledge.save", args, "action-a", document_ids=[])
    assert "digest" not in created and "abcdef123456" not in created["text"]
    assert (await documents.documents())[0]["text"] == args["text"]
    assert (await call("knowledge.list", {}, "list", document_ids=[])) == {"items": []}
    for tool, body in (("knowledge.read", {"id": "report"}), ("knowledge.save", {**args, "rev": 1})):
        with pytest.raises(HTTPException) as error:
            factories.validate(tool, body, document_ids=["other"])
        assert error.value.status_code == 403
    with pytest.raises(HTTPException) as conflict:
        await call("knowledge.save", {**args, "title": "Другое"}, "action-a", document_ids=[])
    assert conflict.value.status_code == 409
    with pytest.raises(HTTPException) as conflict:
        await call("knowledge.save", args, "action-b", document_ids=[])
    assert conflict.value.status_code == 409
    await call("knowledge.save", {**DOC, "id": "other"}, "action-c")
    items = (await call("knowledge.list", {}, "list", document_ids=["report"]))["items"]
    assert [i["id"] for i in items] == ["report"] and "text" not in items[0]
    saved = await call("knowledge.save", {**args, "rev": 1}, "action-d", document_ids=["report"])
    assert saved["rev"] == 2
    assert await call("knowledge.read", {"id": "report"}, "get", document_ids=["report"]) == saved
    assert [d["id"] for d in await documents.context(["other", "report"])] == ["other", "report"]
    with pytest.raises(HTTPException) as missing:
        await documents.context(["absent"])
    assert missing.value.status_code == 404


async def test_office_execution(sqlite_db):
    await seed_tasks()
    args = {"title": "Карточка", "goal": "Проверить", "priority": 2, "project": "Office"}
    task = await factories.execute("office.create_task", args, "event:1")
    assert task["created"] and task["task_id"].startswith(adapters.TASK_PREFIX)
    replay = await factories.execute("office.create_task", args, "event:1")
    assert not replay["created"] and replay["task_id"] == task["task_id"]
    with pytest.raises(HTTPException) as conflict:
        await factories.execute("office.create_task", {**args, "goal": "Другое"}, "event:1")
    assert conflict.value.status_code == 409
    data = await factories.execute("office.queue", {"project": "Office"}, "queue")
    assert [t["task_id"] for t in data["items"]] == [task["task_id"]]
    for project in ("office", "oFfIcE"):
        matching = await factories.execute("office.queue", {"project": project}, "queue")
        assert matching["items"] == data["items"] and matching["counts"] == data["counts"]
    card = await factories.execute("office.task", {"task_id": "T-held"}, "card")
    assert "abcdef123456" not in json.dumps(card) and "session" not in card["item"]["holder"]
    assert "data" not in card["events"][0] and card["questions"]
    assert (await factories.execute("office.sla", {"days": 1}, "sla"))["window_days"] == 1


async def test_office_queue_previews_a_long_step_and_the_card_keeps_all_of_it(sqlite_db):
    await seed_tasks()
    long = "ш" * adapters.STEP_PREVIEW + "хвост"
    async with get_session() as session:
        for task_id, step in (("T-held", long), ("T-free", "ш" * adapters.STEP_PREVIEW)):
            await session.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == task_id)
                                  .values(next_action=step))
    items = {t["task_id"]: t for t in (await factories.execute("office.queue", {}, "queue"))["items"]}
    assert items["T-held"]["next_step"] == "ш" * adapters.STEP_PREVIEW + "…"
    assert items["T-held"]["next_step_chars"] == len(long)
    assert items["T-free"]["next_step"] == "ш" * adapters.STEP_PREVIEW and "next_step_chars" not in items["T-free"]
    card = await factories.execute("office.task", {"task_id": "T-held"}, "card")
    assert card["item"]["next_step"] == long


async def test_an_edit_of_the_hidden_part_makes_the_queue_new(sqlite_db):
    await seed_tasks()

    async def seen(tail: str) -> tuple[dict, str]:
        async with get_session() as session:
            await session.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "T-held")
                                  .values(next_action="ш" * adapters.STEP_PREVIEW + tail))
        result = await factories.execute("office.queue", {}, "queue")
        row = {"agent": "a", "version": 1, "policy_rev": 0, "grant_rev": 1, "prompt": "p", "actions": [
            {"tool": "office.queue", "args": {}, "status": "done", "result": result, "prefetch": True}]}
        return next(t for t in result["items"] if t["task_id"] == "T-held"), economy.fingerprint(row, [])

    before, same, after = await seen("слить"), await seen("слить"), await seen("ждать")
    assert before[1] == same[1] != after[1]
    # Only the digest tells them apart: the visible start and the length are equal.
    assert {k for k in before[0] if before[0][k] != after[0][k]} == {"next_step_digest"}


async def test_office_queue_uses_canonical_project_key(sqlite_db):
    await seed_tasks()
    async with get_session() as session:
        for task_id, project in (("T-held", "muai"), ("T-free", "Vera")):
            await session.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == task_id)
                                  .values(project=project))
    for project in ("vera", "Vera", "VERA", " vera ", "muai", "MUAI", "Вера"):
        data = await factories.execute("office.queue", {"project": project}, "queue")
        assert sorted(t["task_id"] for t in data["items"]) == ["T-free", "T-held"], project
    other = await factories.execute("office.queue", {"project": "office"}, "queue")
    assert other["items"] == []
    for bad in ("", "  ", "проект", "bad name!", "x" * 65):
        with pytest.raises(HTTPException) as refused:
            await factories.execute("office.queue", {"project": bad}, "queue")
        assert refused.value.status_code == 422 and "project" in refused.value.detail


async def test_factories_validation_and_inputs():
    catalog = factories.catalog()
    assert [s["id"] for s in catalog] == ["office", "vera", "broker", "knowledge", "editor", "threads"]
    tools = {t["id"]: t for s in catalog for t in s["tools"]}
    assert {k for k, t in tools.items() if t["write"]} == {
        "editor.cover", "editor.text_photo", "knowledge.save", "office.create_task",
        "threads.publish", "threads.publish_container", "threads.manage_reply", "threads.delete",
    }
    assert {k for k, t in tools.items() if k.startswith("threads.") and not t["write"]} == {
        "threads.profile", "threads.posts", "threads.replies", "threads.mentions", "threads.insights", "threads.search",
    }
    assert tools["editor.public_search"]["write"] is False
    assert all(t["schema"]["additionalProperties"] is False for t in tools.values())
    assert "client_id" not in tools["office.create_task"]["schema"]["properties"]
    for name, args in (("unknown", {}), ("broker.models", {"key": "x"}),
                       ("office.sla", {"days": "2"}), ("knowledge.save", {"id": "x"})):
        with pytest.raises(HTTPException) as exc:
            factories.validate(name, args)
        assert exc.value.status_code == 422
    now = datetime.now(UTC)
    obj = factories.normalize("vera", "chat", {
        "at": now, "metadata": {"secret": "x"}, "messages": [
            {"text": "token=abcdef123456", "labels": {"owner": "x"},
             "apiKey": "abcdef123456", "token": "x", "_origin": "private"}
        ],
    })
    assert obj["payload"]["at"] == now.isoformat() and "metadata" not in obj["payload"]
    assert "abcdef123456" not in json.dumps(obj) and "private" not in json.dumps(obj)
    assert not {"labels", "token"}.intersection(obj["payload"]["messages"][0])


async def test_broker_uses_existing_scope(monkeypatch):
    stub = AsyncMock(return_value={"jobs": [
        {"job_id": 7, "labels": {"source": "vera-studio", "debug": "private"}, "key": "private"},
        {"job_id": 8, "labels": {"source": "other"}},
    ]})
    monkeypatch.setattr(studio_broker, "request", stub)
    result = await factories.execute("broker.jobs", {}, "read")
    assert [job["job_id"] for job in result["jobs"]] == [7]
    assert "private" not in json.dumps(result)
    stub.assert_awaited_once_with("jobs", **{"label.source": "vera-studio", "limit": "40"})


async def test_vera_reads_local_hub_without_credentials(sqlite_db):
    async with get_session() as session:
        session.add(HubUpstreamRow(project="vera", slug="demo", url="https://private.invalid",
                                   secret_enc="private", tool_count=7))
    data = await factories.execute("vera.hub", {}, "read-hub")
    assert data["items"][0]["tool_count"] == 7
    assert "private" not in json.dumps(data)
    assert "secret_enc" not in data["items"][0]


async def test_office_task_pages_the_whole_journal(sqlite_db):
    await seed_tasks()
    long = adapters.EVENTS_LIMIT + 15
    async with get_session() as session:
        session.add_all([RoomTaskEventRow(room="main", task_id="T-free", agent="codex", text=f"запись {n}",
                                          kind="heartbeat" if n % 50 == 0 else "progress", at=datetime(2026, 12, 23))
                         for n in range(long)])
    async with get_session() as session:
        story = list((await session.scalars(select(RoomTaskEventRow.id).where(
            RoomTaskEventRow.room == "main", RoomTaskEventRow.task_id == "T-free",
            RoomTaskEventRow.kind != "heartbeat").order_by(RoomTaskEventRow.id))).all())
    assert len(story) > adapters.EVENTS_LIMIT
    card = await factories.execute("office.task", {"task_id": "T-free"}, "card")
    assert [e["id"] for e in card["events"]] == story[-adapters.EVENTS:] and "data" not in card["events"][0]
    pages, before = [], None
    while page := (await factories.execute(
            "office.task", {"task_id": "T-free", "events": 90, "before_id": before}, "card")):
        assert page["events_total"] == card["events_total"] == len(story)
        if not page["events"]:
            break
        pages = [e["id"] for e in page["events"]] + pages
        before = page["events"][0]["id"]
    assert pages == story
