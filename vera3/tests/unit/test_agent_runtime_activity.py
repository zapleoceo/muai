"""Only real, project-scoped work contributes to the shared Office scene."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import agent_runtime_activity as activity
from dashboard.console import studio_broker
from server_dispatcher.accounting import record_usage
from server_dispatcher.queue_client import QueueClient
from vera_shared import outgoing_editor
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.llm.agent_registry import TEMPLATES, prepare_payload
from vera_shared.llm.runtime_activity import runtime_stamp
from vera_shared.llm.usage_receipts import save_receipt

pytestmark = pytest.mark.asyncio
URL = "/console/api/agents/activity"


@pytest.fixture(autouse=True)
def uncached(monkeypatch):
    monkeypatch.setattr(activity, "_cache", None)
    monkeypatch.setattr(activity, "_lock", asyncio.Lock())


def job(ident, labels, status="running"):
    return {"job_id": ident, "status": status, "labels": labels, "created_at": "2026-12-30T10:00:00",
            "started_at": "2026-12-30T10:00:01Z" if status == "running" else None,
            "trace_id": "private-trace", "idempotency_key": "private-ticket", "text": "private-body"}


def page(*jobs):
    return {"jobs": list(jobs), "pagination_complete": True, "next_cursor": None}


async def labels(tool):
    return (await prepare_payload(tool, {"messages": [
        {"role": "system", "content": TEMPLATES[tool]}, {"role": "user", "content": "private-user"}]}))["labels"]


async def test_coalesced_work_and_finished_receipt_override_the_cached_job(sqlite_db, monkeypatch):
    draft, editor = await labels("draft"), await labels("outgoing-editor")
    assert draft["editor_version"] == "0"
    assert "editor_version" not in editor

    async def broker(path, **params):
        assert path == "jobs" and params["label.office_runtime"] == "vera" and "post" not in params
        await asyncio.sleep(0)
        return page(job(11, draft)) if params["status"] == "running" else page(job(12, editor, "pending"))

    read = AsyncMock(side_effect=broker)
    monkeypatch.setattr(studio_broker, "request", read)
    one, two = await asyncio.gather(*(activity.runtime_activity([], datetime.now(UTC)) for _ in range(2)))
    assert one == two and one.available and one.complete and read.await_count == 2
    assert {(j.id, j.role, j.editor, j.status) for j in one.jobs} == {
        ("job:11", "secretary", True, "running"), ("job:12", "editor", False, "pending")}
    assert {r.id for r in one.roles if not r.tracked} == {"developer"}
    assert "private-" not in one.model_dump_json()
    await save_receipt("office.draft", 11, {"labels": draft}, agent="draft")
    async with client(console_app()) as api:
        data = (await api.get(URL)).json()["runtime"]
    matches = [j for j in data["jobs"] if j["id"] == "job:11"]
    assert len(matches) == 1 and matches[0]["status"] == "done"
    assert matches[0]["editor"] and matches[0]["completed_at"].endswith("Z")
    assert read.await_count == 2


async def test_real_studio_request_preserves_required_labels_and_does_not_leak_profile(sqlite_db, monkeypatch):
    send = AsyncMock(return_value={"job_id": 54})
    monkeypatch.setattr(studio_broker, "request", send)
    await studio_broker.submit(
        {"persona": outgoing_editor.instruction(channel="telegram_bot", audience="public", purpose="post"),
         "agent_def_id": "staff-beer-ai", "version": 11},
        {"id": "synthetic", "chat": "chat:fast"}, "private-task", "batch", "nonce")
    meta = send.await_args.kwargs["post"]["labels"]
    assert meta == {"agent": "staff-beer-ai", "source": "vera-studio", "version": "11", "registry_agent": "studio",
                    "employee": "analyst", "office_runtime": "vera", "editor_version": "0", "prompt_version": "0"}
    assert runtime_stamp(meta) == "staff-beer-ai+editor"
    assert runtime_stamp({**meta, "agent": "private-profile"}) == "studio+editor"
    assert runtime_stamp({**meta, "office_runtime": "unknown"}) is None
    assert runtime_stamp({**meta, "employee": "editor"}) is None


async def test_incomplete_or_foreign_data_does_not_imply_sleep(sqlite_db, monkeypatch):
    valid = await labels("draft")
    foreign = {**valid, "office_runtime": "other"}
    rows = [job(2, valid), job(4, foreign), job(5, {**valid, "agent": "private-tool"}), job(True, valid)]

    async def broker(path, **kwargs):
        if kwargs["status"] == "pending":
            raise TimeoutError()
        return {**page(*rows), "next_cursor": "private-value"}

    monkeypatch.setattr(studio_broker, "request", broker)
    view = await activity.runtime_activity([], datetime.now(UTC))
    assert view.available and not view.complete
    assert [j.id for j in view.jobs] == ["job:2"]
    assert "private-" not in view.model_dump_json()


async def test_timeout_leaves_roles_and_room_data_available(sqlite_db, monkeypatch):
    async def stall(*args, **kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(activity, "TIMEOUT_S", 0.01)
    monkeypatch.setattr(studio_broker, "request", stall)
    async with client(console_app()) as api:
        data = (await api.get(URL)).json()
    view = data["runtime"]
    assert not view["available"] and not view["complete"] and not view["jobs"]
    assert "editor" in {r["id"] for r in view["roles"]}
    assert "broker" in data and "stations" in data


async def test_short_dispatcher_call_keeps_only_its_verified_receipt(sqlite_db, monkeypatch):
    monkeypatch.setattr(studio_broker, "request", AsyncMock(return_value=page()))
    request = await labels("dispatcher")
    result = QueueClient._done({"labels": {**request, "secret": "private-value"}, "text": "private-event"}, 10, 99)
    assert result.usage["runtime"] == "dispatcher" and "labels" not in result.usage
    await record_usage(SimpleNamespace(item_id=7, task_id=None), [result.usage])
    async with client(console_app()) as api:
        view = (await api.get(URL)).json()["runtime"]
    assert [(j["agent"], j["status"]) for j in view["jobs"]] == [("dispatcher", "done")]
    assert "private-" not in str(view)


async def test_studio_receipt_uses_actual_actor_but_exposes_no_new_detail_fields(sqlite_db, monkeypatch):
    from dashboard.console.studio import studio_result
    from dashboard.console.studio_team import scheduler

    meta = {"office_runtime": "vera", "source": "vera-studio", "registry_agent": "studio",
            "agent": "staff-beer-ai", "employee": "analyst", "editor_version": "0"}
    saved = {**job(18, meta, "done"), "text": "private-body"}
    monkeypatch.setattr(studio_broker, "request", AsyncMock(return_value=saved))
    monkeypatch.setattr(scheduler.engine, "advance", AsyncMock())
    await scheduler.poll({"jobs": [18], "plan": "weekly"})
    result = await studio_result(18)
    assert "runtime" not in result and "labels" not in result
    monkeypatch.setattr(studio_broker, "request", AsyncMock(return_value=page()))
    async with client(console_app()) as api:
        view = (await api.get(URL)).json()["runtime"]
    assert [(j["agent"], j["editor"]) for j in view["jobs"]] == [("staff-beer-ai", True)]
    assert "private-" not in str(view)


async def test_only_unexpired_sent_and_latest_pending_handoff_are_active(sqlite_db, monkeypatch):
    now = datetime.now(UTC).replace(tzinfo=None)
    monkeypatch.setattr(studio_broker, "request", AsyncMock(return_value=page()))
    async with get_session() as db:
        db.add_all([RoomTaskRow(room="main", task_id="A", title="A", created_by="a"),
                    RoomTaskRow(room="main", task_id="B", title="B", created_by="a", pending_handoff_to="b"),
                    OfficeExecutorRow(executor_id="x", principal="b", runtime="test", machine="device"),
                    RoomLeaseInstanceRow(instance_id="x", principal="b", epoch=1, secret_sha256="private")])
        await db.flush()
        for ident, state, delay in (("past", "sent", -10), ("now", "sent", 80), ("gone", "declined", 80)):
            db.add(OfficeOfferRow(offer_id=ident, room="main", task_id="A", executor_id="x", round=1,
                                  offer_epoch=1, state=state, expires_at=now + timedelta(seconds=delay)))
            db.add(RoomTaskEventRow(room="main", task_id="A", agent="x", kind="offer_sent", at=now,
                                    data={"offer_id": ident, "executor_id": "x"}))
        for ident in ("old", "new"):
            db.add(RoomTaskEventRow(room="main", task_id="B", agent="a", kind="handoff_offer", at=now,
                                    data={"offer_id": ident, "to": "b", "action": "offer"}))
    async with client(console_app()) as api:
        data = (await api.get(URL)).json()
    assert {r["offer_id"] for r in data["handoffs"] if r["active"]} == {"now", "new"}
    assert data["runtime"]["complete"] and not data["runtime"]["jobs"]
