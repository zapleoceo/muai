"""Synthetic data only: real authenticated journal endpoint and privacy projection."""
from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard.console import office_journal
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_department import DepartmentRunRow as Run
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task

PATH = "/console/api/office/journal"
NOW = datetime(2026, 12, 23, 12)


async def seed_journal(monkeypatch):
    monkeypatch.setattr(office_journal, "utc_naive_now", lambda: NOW)
    async with get_session() as db:
        db.add_all([
            Task(room="main", task_id="personal-card", created_by="dot", note="do-not-emit-note",
                 refs=[{"kind": "event", "ref": "42"}]),
            Task(room="main", task_id="STEP-42", project="IT Step", created_by="dot", title="do-not-emit-work"),
            Task(room="another", task_id="other-room", created_by="dot"),
        ])
        at = NOW - timedelta(hours=1)
        for ix, (room, key, kind, agent) in enumerate([
            ("main", "personal-card", "claimed", "dot"),
            ("main", "personal-card", "answered", "owner"),
            ("main", "personal-card", "qa_passed", "duet"),
            ("main", "personal-card", "heartbeat", "dot"),
            ("main", "personal-card", "metadata_updated", "dot"),
            ("main", "STEP-42", "done", "dot"),
            ("another", "other-room", "done", "dot"),
        ]):
            db.add(Event(room=room, task_id=key, kind=kind, agent=agent, text="do-not-emit-body",
                         at=at + timedelta(seconds=ix), data={"model_served": "sonnet"} if kind == "qa_passed" else None))
        db.add(Event(room="main", task_id="personal-card", kind="progress", agent="dot",
                     at=NOW - timedelta(days=61)))
        # Listener receipt must point to a real event with a matching room and card.
        await db.flush()
        for ix, (source, ref, room, key) in enumerate([
            ("office", "1", "main", "personal-card"),
            ("office", "7", "another", "other-room"),
            ("office", "6", "main", "STEP-42"),
            ("office", "1", "main", "STEP-42"),
            ("vera", "1", "main", "personal-card"),
            ("office", "999", "main", "personal-card"),
        ]):
            created = datetime(2026, 12, 23, 1)
            db.add(Run(id=f"dep-{ix}", source=source, kind="blocked", external_id=ref, state="unmatched",
                       priority="batch", rank=2, digest="d", actions=[], details={}, created_at=created,
                       updated_at=created,
                       data={"payload": {"room": room, "task_id": key, "body": "do-not-emit-department"}}))
        for workflow, meter in [
            ("office-run", {"agent": "dot", "task": "personal-card", "billing_type": "paid", "billed_usd": 0.025}),
            ("office-run", {"agent": "dot", "task": "personal-card"}),
            ("office-run", {"task": "personal-card", "billing_type": "paid", "billed_usd": 0.3}),
            ("office-run", {"agent": "triage", "task": "personal-card", "billing_type": "paid", "billed_usd": 0.02}),
            ("office-run", {"agent": "dispatcher", "task": "personal-card", "billing_type": "paid", "billed_usd": 0.03}),
            ("office-run", {"agent": "do-not-emit-foreign-cost", "room": "another", "task": "personal-card",
                            "billing_type": "paid", "billed_usd": 0.35}),
            ("office-run", {"agent": "do-not-emit-work-cost", "task": "STEP-42", "billing_type": "paid", "billed_usd": 0.35}),
            ("ordinary", {"agent": "do-not-emit-unlinked-cost", "task": "personal-card", "billing_type": "paid",
                          "billed_usd": 0.35}),
        ]:
            db.add(Call(provider="test", model="unused", capability="chat", meter=meter, workflow=workflow,
                        created_at=at, cost_usd=100))
        item = Inbox(source_kind="event", source_ref="42", source="gmail", summary="do-not-emit-email",
                     task_id="personal-card")
        db.add(item)
        await db.flush()
        db.add(Attempt(item_id=item.id, n=1, model="flash", at=at, error_kind="timeout", outcome="error"))
        for ref, linked in [("43", None), ("44", "other-room"), ("45", "STEP-42"), ("46", "personal-card")]:
            foreign = Inbox(source_kind="event", source_ref=ref, source="gmail", task_id=linked)
            db.add(foreign)
            await db.flush()
            db.add(Attempt(item_id=foreign.id, n=1, at=at, model="do-not-emit-attempt", outcome="error"))


@pytest.mark.asyncio
async def test_journal_scope_and_facts(sqlite_db, monkeypatch):
    await seed_journal(monkeypatch)
    app = console_app()
    async with client(app, signed_in=False) as anon, client(app) as owner:
        assert (await anon.get(PATH)).status_code == 401
        result = await owner.get(PATH, params={"period": "60d"})
        assert result.status_code == 200
        assert result.headers["cache-control"] == "no-store"
        assert "do-not-emit-" not in result.text
        assert "STEP-42" not in result.text and "other-room" not in result.text
        data = result.json()
        assert data["unmatched"] == 1
        assert len(data["items"]) == 5
        claim = next(row for row in data["items"] if row["action"] == "Задача принята")
        assert claim["reference"] == {"room": "main", "task": "personal-card"}
        assert [r["action"] for r in claim["following"]] == ["Владелец ответил", "ОТК принял"]
        attempt = next(row for row in data["items"] if row["type"] == "inbox")
        assert attempt["reference"] == {"inbox": "42"}
        assert (attempt["model"], attempt["error"]) == ("flash", "timeout")
        costs = {r["agent"]: r for r in data["costs"]}
        assert costs["dot"] == {"agent": "dot", "role": None, "usd": 0.025, "priced": 1, "unknown": 1}
        assert costs["Не зафиксировано"]["usd"] == 0.3
        assert costs["triage"]["role"] == costs["dispatcher"]["role"] == "Секретарь"
        assert costs["triage"]["usd"] == 0.02
        assert costs["dispatcher"]["usd"] == 0.03
        filtered = (await owner.get(PATH, params={"agent": "dot", "task": "personal-card"})).json()
        assert len(filtered["items"]) == 1 and filtered["unmatched"] is None
        assert len(filtered["costs"]) == 1
        assert (await owner.get(PATH, params={"period": "61d"})).status_code == 422


@pytest.mark.asyncio
async def test_sends_are_in_the_journal(sqlite_db, monkeypatch):
    monkeypatch.setattr(office_journal, "utc_naive_now", lambda: NOW)
    async with get_session() as db:
        db.add_all([Task(room="main", task_id="personal-card", created_by="dot"),
                    Task(room="main", task_id="STEP-42", project="IT Step", created_by="dot")])
        for ix, (key, step) in enumerate([("personal-card", "sent"), ("personal-card", "unknown"),
                                          ("STEP-42", "sent")]):
            db.add(Event(room="main", task_id=key, kind="metadata_updated", agent="dot",
                         text=f"{step}: Иван", data={"send": {"step": step}},
                         at=NOW - timedelta(minutes=9 - ix)))
    async with client(console_app()) as owner:
        work, unknown, sent = (await owner.get(PATH)).json()["items"]
    assert (sent["action"], sent["reason"], sent["result"]) == (
        "Отправлено человеку", "sent: Иван", "Подтверждено")
    assert unknown["result"] == "Проблема" and unknown["error"] == "Исход отправки неизвестен"
    assert work["action"] == "Отправлено человеку" and work["reason"] is None
