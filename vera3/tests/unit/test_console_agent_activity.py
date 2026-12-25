"""Фактические связи на карте агентов, без текста переписки и чужих задач."""
from datetime import UTC, datetime, timedelta

import pytest
from console_kit import client, console_app
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorEventRow as Registration
from vera_shared.db.models_office_registry import OfficeExecutorRow as Executor
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance

pytestmark = pytest.mark.asyncio
URL = "/console/api/agents/activity"


async def test_agent_activity_owner_only_and_not_cached(sqlite_db):
    app = console_app()
    async with client(app, signed_in=False) as anon:
        assert (await anon.get(URL)).status_code == 401
    async with client(app) as owner:
        response = await owner.get(URL)
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert response.json()["generated_at"].endswith("Z")
    assert "no-store" in response.headers["cache-control"]


async def test_agent_activity_proves_direction_from_room_metadata(sqlite_db):
    time = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)

    def event(kind, seconds, agent=None, session=None, data=None):
        return Event(room="main", task_id="A", kind=kind, at=time + timedelta(seconds=seconds),
                     agent=agent, session=session, data=data, text="hidden-event-text", account="hidden-account")

    def message(message_id, status, to):
        return Message(room="main", task_id="A", message_id=message_id, from_agent="vera", from_session="office",
                       to_agent=to, status=status, body="hidden-message-body", created_at=time)

    async with get_session() as db:
        db.add_all([
            Task(room="main", task_id="A", title="Задача token=abcdefghijklmnop", created_by="codex"),
            Instance(instance_id="worker", principal="claude", epoch=2, secret_sha256="hidden-digest"),
            Executor(executor_id="worker", principal="claude", runtime="test", machine="test-device"),
            Registration(executor_id="worker", at=time, kind="hello", data={"epoch": 1}),
            Registration(executor_id="worker", at=time + timedelta(seconds=9), kind="reconnect", data={"epoch": 2}),
            event("offer_sent", 1, data={"executor_id": "worker", "offer_epoch": 2}),
            event("claimed", 2, "claude", data={"via": "office_accept", "executor_id": "worker"}),
            event("offer_accepted", 3, "claude", data={"executor_id": "worker"}),
            event("handoff_offer", 4, "claude", "cloud", {"action": "offer", "to": "codex", "offer_id": "handoff-a"}),
            event("handoff_accept", 5, "codex", "Acer", {"from": "claude", "offer_id": "handoff-a"}),
            event("handoff_offer", 6, "codex", "Acer", {"action": "decline", "to": "codex"}),
            event("progress", 7, "codex", "Acer", {"to": "fake"}),
            message("one", "request", "dot"), message("two", "question", "codex"),
            message("three", "request", None), message("four", "info", "codex"),
            message("handoff-a", "request", "codex"),
        ])
    async with client(console_app()) as owner:
        response = await owner.get(URL)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [r["kind"] for r in items] == [
        "progress", "handoff_accept", "handoff_offer", "offer_accepted", "offer_sent", "question", "request",
    ]
    rows = {r["kind"]: r for r in items}
    assert rows["progress"]["source"]["session"] == "Acer"
    assert rows["progress"]["target"] is None
    assert rows["handoff_accept"]["source"]["session"] == "cloud"
    assert rows["handoff_accept"]["target"]["session"] == "Acer"
    assert rows["handoff_offer"]["target"] == {"agent": "codex", "session": None, "reference": None}
    assert rows["offer_sent"]["source"]["agent"] == "dispatcher"
    assert rows["offer_sent"]["target"]["agent"] == "claude"
    assert rows["offer_sent"]["target"]["reference"] is None
    assert rows["offer_accepted"]["target"]["reference"] is None
    assert rows["request"]["source"]["session"] == "office"
    assert rows["request"]["target"]["agent"] == "dot"
    assert rows["request"]["id"].startswith("message:")
    assert rows["progress"]["id"].startswith("event:")
    assert not any(value in response.text for value in ("hidden-", "abcdefghijklmnop", "fake"))


async def test_stations_without_a_session_report_their_last_real_trace(sqlite_db):
    now = datetime.now(UTC).replace(tzinfo=None)

    def request(message_id, minutes, sender, session, to="codex", status="request"):
        return Message(room="main", task_id="A", message_id=message_id, from_agent=sender, from_session=session, to_agent=to,
                       status=status, body="hidden-body", created_at=now - timedelta(minutes=minutes))

    async with client(console_app()) as owner:
        assert (await owner.get(URL)).json()["stations"] == {}
        async with get_session() as db:
            db.add_all([
                Event(room="main", task_id="A", kind="watchdog_action", at=now - timedelta(minutes=9), data={"action": "escalate"}),
                Event(room="main", task_id="A", kind="watchdog_action", at=now - timedelta(minutes=4), text="hidden-text",
                      data={"action": "pm_requeue"}),
                Event(room="main", task_id="A", kind="watchdog_action", at=now - timedelta(days=2), data={"action": "checkpoint"}),
                Event(room="main", task_id="A", kind="qa_rejected", at=now - timedelta(hours=9), agent="office-qa"),
                Event(room="main", task_id="A", kind="qa_passed", at=now - timedelta(days=8), agent="office-qa"),
                request("old", 30, "claude", "first"), request("lead", 12, "claude", "lead"),
                # Программа без сессии, ответ и письмо самому себе координацией не считаются.
                request("program", 1, "watchdog", None), request("info", 2, "dot", "DOT", status="info"),
                request("self", 3, "codex", "loop"),
            ])
        response = await owner.get(URL)
    found = response.json()["stations"]
    assert {key: (row["what"], row["agent"], row["session"]) for key, row in found.items()} == {
        "watch": ("вернул карточку в очередь", None, None), "check": ("вернул на доработку", None, None), "pm": ("дал поручение", "claude", "lead")}
    assert "hidden" not in response.text


async def test_handoff_acceptance_uses_one_exact_prior_offer(sqlite_db):
    now = datetime.now(UTC).replace(tzinfo=None)
    older = now - timedelta(hours=7)

    def offer(session, *, sender="claude", recipient="codex", room="main"):
        return Event(room=room, task_id="A", kind="handoff_offer", at=older,
                     agent=sender, session=session,
                     data={"action": "offer", "to": recipient, "offer_id": "handoff-a"})

    async with get_session() as db:
        db.add_all([
            Task(room="main", task_id="A", title="Передача", created_by="claude"),
            offer("older-attempt"), offer("exact"),
            offer("wrong-sender", sender="other"), offer("wrong-recipient", recipient="other"),
            offer("wrong-room", room="other"),
            Event(room="main", task_id="A", kind="handoff_accept", at=now - timedelta(seconds=2),
                  agent="codex", session="recipient", data={"from": "claude", "offer_id": "handoff-a"}),
            offer("written-after-acceptance"),
        ])
    async with client(console_app()) as owner:
        response = await owner.get(URL)
    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    assert len(rows) == 1
    assert rows[0]["kind"] == "handoff_accept"
    assert rows[0]["source"] == {"agent": "claude", "session": "exact", "reference": None}
    assert rows[0]["target"] == {"agent": "codex", "session": "recipient", "reference": None}


async def test_agent_activity_bounds_the_window_and_keeps_work_cards(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "office-room")
    time = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)

    def event(task_id, *, at=time, room="office-room"):
        return Event(room=room, task_id=task_id, kind="done", at=at, agent="codex")

    async with get_session() as db:
        db.add_all([
            Task(room="office-room", task_id="mine", title="Личное", created_by="codex"),
            Task(room="office-room", task_id="job", project="IT STEP", created_by="codex"),
            Task(room="office-room", task_id="old", created_by="codex"),
            Task(room="main", task_id="mine", title="Другая комната", created_by="codex"),
            event("job", at=time + timedelta(minutes=1)), event("missing"), event("old", at=time - timedelta(days=1)), event("mine", room="main"),
            *(event("mine", at=time + timedelta(seconds=i)) for i in range(40)),
        ])
    async with client(console_app()) as owner:
        initial = (await owner.get(URL)).json()["items"]
        repeat = (await owner.get(URL)).json()["items"]
    assert len(initial) == 35
    assert repeat == initial
    assert {(r["room"], r["task_id"], r["title"]) for r in initial} == {
        ("office-room", "mine", "Личное"), ("office-room", "job", "job")}
    assert [r["at"] for r in initial] == sorted((r["at"] for r in initial), reverse=True)


async def test_handoffs_of_the_hour_survive_a_busy_journal(sqlite_db):
    now = datetime.now(UTC).replace(tzinfo=None)

    def event(kind, minutes, data=None, task="A"):
        return Event(room="main", task_id=task, kind=kind, at=now - timedelta(minutes=minutes), agent="claude", data=data)

    offer = {"action": "offer", "to": "codex", "offer_id": "handoff-a"}
    async with get_session() as db:
        db.add_all([
            Task(room="main", task_id="A", title="Передача", created_by="claude"),
            Task(room="main", task_id="job", project="IT STEP", created_by="claude"),
            event("handoff_offer", 50, offer), event("handoff_offer", 70, offer), event("handoff_offer", 50, offer, "job"),
            *(event("progress", 5) for _ in range(40)),
        ])
    async with client(console_app()) as owner:
        view = (await owner.get(URL)).json()
    assert [r["kind"] for r in view["items"]] == ["progress"] * 35
    # Рабочая карточка в журнале наравне с личной.
    assert sorted((r["kind"], r["task_id"], r["offer_id"]) for r in view["handoffs"]) == [
        ("handoff_offer", "A", "handoff-a"), ("handoff_offer", "job", "handoff-a")]
    assert view["transfers"] == []


async def test_transfers_of_the_week_keep_every_giver_and_open_card(sqlite_db):
    now = datetime.now(UTC).replace(tzinfo=None)

    def accepted(task, hours, giver, taker="codex"):
        return Event(room="main", task_id=task, kind="handoff_accept", at=now - timedelta(hours=hours), agent=taker, session="S",
                     data={"from": giver, "offer_id": f"{task}-{hours}"})

    async with get_session() as db:
        db.add_all([
            Task(room="main", task_id="busy", title="Частая", created_by="claude", status="done"),
            Task(room="main", task_id="open", project="IT STEP", created_by="claude", status="in_progress"),
            Task(room="main", task_id="closed", created_by="claude", status="done"),
            *(accepted("busy", hours, "claude") for hours in range(1, 11)),
            accepted("open", 30, "claude"), accepted("closed", 40, "claude"), accepted("closed", 50, "dot"),
            accepted("open", 60, "claude"), accepted("open", 24 * 8, "pm"),
            Event(room="main", task_id="open", kind="handoff_offer", at=now - timedelta(hours=2), agent="claude",
                  data={"action": "offer", "to": "codex", "offer_id": "x"}),
        ])
    async with client(console_app()) as owner:
        found = (await owner.get(URL)).json()["transfers"]
    assert [(r["task_id"], r["source"]["agent"]) for r in found] == [("busy", "claude")] * 8 + [("open", "claude"), ("closed", "dot")]
    assert {r["kind"] for r in found} == {"handoff_accept"}


async def test_two_offers_of_one_card_at_the_edge_of_the_hour_keep_their_ids(sqlite_db):
    now = datetime.now(UTC).replace(tzinfo=None)

    def event(kind, minutes, agent, data):
        return Event(room="main", task_id="A", kind=kind, at=now - timedelta(minutes=minutes), agent=agent, data=data)

    async with get_session() as db:
        db.add_all([
            Task(room="main", task_id="A", title="Передача", created_by="claude"),
            event("handoff_offer", 61, "claude", {"action": "offer", "to": "codex", "offer_id": "old"}),
            event("handoff_accept", 59, "codex", {"from": "claude", "offer_id": "old"}),
            event("handoff_offer", 5, "claude", {"action": "offer", "to": "codex", "offer_id": "new"}),
            event("handoff_accept", 4, "codex", {"from": "claude"}),
        ])
    async with client(console_app()) as owner:
        view = (await owner.get(URL)).json()
    assert [(r["kind"], r["offer_id"]) for r in view["handoffs"]] == [
        ("handoff_accept", None), ("handoff_offer", "new"), ("handoff_accept", "old")]


async def test_only_registry_agent_ids_in_broker_activity(sqlite_db):
    from vera_shared.db.models import UsageLogRow

    async with get_session() as db:
        for agent in ("pm", "hidden-agent", None, "embedding"):
            db.add(UsageLogRow(provider="hidden-provider", model="hidden-model", capability="chat",
                               meter={"agent": agent, "task": "hidden-task"}, success=agent != "pm"))
        await db.commit()
    async with client(console_app()) as owner:
        response = await owner.get(URL)
    calls = response.json()["broker"]
    assert [(r["agent"], r["success"]) for r in calls] == [("embedding", True), ("pm", False)]
    assert "hidden-" not in response.text
