"""Synthetic data only: real authenticated journal endpoint and privacy projection."""
from datetime import datetime, timedelta

import pytest
from console_kit import client, console_app
from dashboard.console import journal_timeline, office_journal
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_department import DepartmentRunRow as Run
from vera_shared.db.models_inbox import InboxAttemptRow as Attempt
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.agent_names import PRINCIPALS, agent_name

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


@pytest.mark.asyncio
async def test_progress_preview_is_bounded_masked_and_personal(sqlite_db, monkeypatch):
    monkeypatch.setattr(office_journal, "utc_naive_now", lambda: NOW)
    async with get_session() as db:
        db.add_all([Task(room="main", task_id="personal-card", created_by="dot"),
                    Task(room="main", task_id="STEP-42", project="IT Step", created_by="dot")])
        # A synthetic credential fragment must not appear even in a personal report.
        secret = "fake-credential-value"
        db.add_all([Event(room="main", task_id="personal-card", kind="progress", agent="dot",
                         text="Исправлен экран.\npassword=" + secret + " " + "проверка " * 100, at=NOW),
                    Event(room="main", task_id="STEP-42", kind="progress", agent="dot",
                          text="do-not-emit-work-progress", at=NOW),
                    Event(room="main", task_id="personal-card", kind="question", agent="dot",
                          text="do-not-emit-question", at=NOW)])
    async with client(console_app()) as owner:
        response = await owner.get(PATH, params={"summary": "false"})
    assert response.status_code == 200
    assert secret not in response.text and "do-not-emit-" not in response.text
    reports = [row for row in response.json()["items"] if row["action"] == "Отчёт о работе"]
    preview = next(row["reason"] for row in reports if row["reference"])
    assert len(preview) <= 240 and preview.startswith("Исправлен экран. password=[скрыто]")
    assert preview.endswith("…") and "\n" not in preview
    assert next(row["reason"] for row in reports if not row["reference"]) is None


async def seed_many(cards: int = 1, events: int = 300, attempts: int = 0):
    async with get_session() as db:
        db.add_all([Task(room="main", task_id=f"card-{i}", created_by="dot", refs=[{"kind": "event", "ref": "42"}])
                    for i in range(cards)])
        db.add(Task(room="main", task_id="STEP-42", project="IT Step", created_by="dot"))
        # по три события в одну секунду: граница страницы попадает внутрь одинакового времени
        db.add_all([Event(room="main", task_id=f"card-{i % cards}", kind="progress", agent=f"bot-{i}",
                          at=NOW - timedelta(minutes=1 + i // 3)) for i in range(events)])
        item = Inbox(source_kind="event", source_ref="42", source="gmail", task_id="card-0")
        db.add(item)
        await db.flush()
        db.add_all([Attempt(item_id=item.id, n=n + 1, at=NOW - timedelta(minutes=1 + n), model=f"m-{n}", outcome="ok")
                    for n in range(attempts)])


async def pages(owner, **params):
    before, items, count = "", [], 0
    while before is not None:
        data = (await owner.get(PATH, params={"summary": "false", "before": before, **params})).json()
        assert data["limited"] is (data["next"] is not None)
        assert len(data["items"]) <= office_journal._LIMIT
        before, count = data["next"], count + 1
        items += data["items"]
    return items, count


@pytest.mark.asyncio
@pytest.mark.parametrize(("events", "attempts"), [(300, 0), (300, 150), (10, 130), (120, 0), (0, 0)])
async def test_pages_have_every_record_once_in_order(sqlite_db, monkeypatch, events, attempts):
    monkeypatch.setattr(office_journal, "utc_naive_now", lambda: NOW)
    await seed_many(events=events, attempts=attempts)
    async with client(console_app()) as owner:
        items, _ = await pages(owner)
    names = [row["agent"] if row["type"] == "task" else row["model"] for row in items]
    assert sorted(names) == sorted([f"bot-{i}" for i in range(events)] + [f"m-{n}" for n in range(attempts)])
    assert [row["at"] for row in items] == sorted((row["at"] for row in items), reverse=True)


@pytest.mark.asyncio
async def test_timeline_counts_the_entire_search_and_uses_the_same_local_range(sqlite_db, monkeypatch):
    monkeypatch.setattr(office_journal, "utc_naive_now", lambda: NOW)
    await seed_many(events=300, attempts=150)
    async with client(console_app(), signed_in=False) as anon:
        assert (await anon.get(PATH + "/timeline")).status_code in (401, 403)
    async with client(console_app()) as owner:
        summary = (await owner.get(PATH + "/timeline", params={"period": "7d", "tz": "Asia/Ho_Chi_Minh"})).json()
        assert summary["total"] == 450
        bucket = summary["buckets"][-1]
        assert bucket == {"from_at": "2026-12-22T17:00:00+00:00", "until_at": "2026-12-23T17:00:00+00:00",
                          "actions": 300, "confirmed": 150, "problems": 0}
        items, count = await pages(owner, from_at=bucket["from_at"], until_at=bucket["until_at"])
        assert count > 1 and len({row["key"] for row in items}) == 450
        items, _ = await pages(owner, from_at=summary["buckets"][-2]["from_at"], until_at=bucket["from_at"])
        assert items == []
        filtered = (await owner.get(PATH + "/timeline", params={"q": "Отчёт о работе"})).json()
        assert filtered["total"] == 300


@pytest.mark.asyncio
async def test_timeline_has_no_hidden_search_matches_or_assumed_success(sqlite_db, monkeypatch):
    await seed_journal(monkeypatch)
    async with get_session() as db:
        known = await db.scalar(select(Inbox.id).where(Inbox.source_ref == "42"))
        db.add(Attempt(item_id=known, n=2, model="synthetic", at=NOW, outcome="unknown"))
    async with client(console_app()) as owner:
        result = (await owner.get(PATH + "/timeline")).json()
        assert result["total"] == 6
        assert len(result["buckets"]) == 24
        assert [sum(bucket[key] for bucket in result["buckets"])
                for key in ("actions", "confirmed", "problems")] == [3, 2, 1]
        for hidden in ("STEP-42", "do-not-emit-work", "other-room"):
            assert (await owner.get(PATH + "/timeline", params={"q": hidden})).json()["total"] == 0


def test_timeline_contains_the_current_hour_after_a_half_hour_clock_change():
    now = datetime(2026, 4, 4, 15, 15)
    edges = journal_timeline.buckets("24h", "Australia/Lord_Howe", now)
    assert edges[-2] <= now < edges[-1]
    assert edges[0] == now - timedelta(hours=24)


@pytest.mark.asyncio
async def test_timeline_keeps_the_partial_hours_at_both_ends(sqlite_db, monkeypatch):
    now = NOW.replace(minute=15)
    start = now - timedelta(hours=24)
    tick = timedelta(microseconds=1)
    monkeypatch.setattr(office_journal, "utc_naive_now", lambda: now)
    async with get_session() as db:
        db.add(Task(room="main", task_id="rolling", created_by="dot"))
        db.add_all([Event(room="main", task_id="rolling", agent="dot", kind="progress", at=at)
                    for at in (start - tick, start, start + timedelta(minutes=18), now, now + tick)])
    async with client(console_app()) as owner:
        graph = (await owner.get(PATH + "/timeline")).json()
        first, last = graph["buckets"][0], graph["buckets"][-1]
        assert graph["total"] == 3 and len(graph["buckets"]) == 25
        assert first["from_at"] == "2026-12-22T12:15:00+00:00" and first["actions"] == 2
        assert last["from_at"] == "2026-12-23T12:00:00+00:00" and last["actions"] == 1
        rows, _ = await pages(owner, from_at=last["from_at"], until_at=last["until_at"])
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_search_covers_action_agent_and_visible_card(sqlite_db, monkeypatch):
    await seed_journal(monkeypatch)
    async with client(console_app()) as owner:
        async def found(q):
            return [(row["action"], row["subject"]) for row in (await pages(owner, q=q))[0]]

        assert await found("ОТК ПРИНЯЛ") == [("ОТК принял", "Личная задача")]
        assert await found("дима") == [("Владелец ответил", "Личная задача")]
        assert await found("duet") == [("ОТК принял", "Личная задача")]
        assert len(await found("personal-c")) == 4
        assert await found("выполнена") == [("Задача выполнена", "Рабочая задача")]
        # номер рабочей карточки на экране скрыт, и поиск его не подтверждает
        assert await found("STEP-42") == [] and await found("do-not-emit-work") == []
        assert await found("%") == []


@pytest.mark.asyncio
async def test_page_request_skips_the_summary_and_checks_the_cursor(sqlite_db, monkeypatch):
    await seed_journal(monkeypatch)
    async with client(console_app()) as owner:
        page = (await owner.get(PATH, params={"summary": "false"})).json()
        assert (page["costs"], page["unmatched"], page["next"]) == ([], None, None)
        assert (await owner.get(PATH)).json()["costs"]
        for bad in ("x", "2026-13-45T00:00:00.000000|task|1|0", "2026-12-23T00:00:00.000000|other|1|0"):
            assert (await owner.get(PATH, params={"before": bad})).status_code == 422


@pytest.mark.asyncio
async def test_search_finds_every_name_the_screen_shows(sqlite_db, monkeypatch):
    monkeypatch.setattr(office_journal, "utc_naive_now", lambda: NOW)
    async with get_session() as db:
        db.add_all([Task(room="main", task_id="vera-inbox-77", created_by="dot"),
                    Task(room="main", task_id="trip", created_by="dot", title="Билеты в Далат", personal=True)])
        db.add_all([Event(room="main", task_id="trip", kind="progress", agent=agent, at=NOW - timedelta(minutes=n + 1))
                    for n, agent in enumerate(PRINCIPALS)])
        db.add(Event(room="main", task_id="vera-inbox-77", kind="created", agent="dot", at=NOW))
        db.add(Event(room="main", task_id="trip", kind="progress", agent="dot", session="PM_Astra_Acer_finance", at=NOW))
    async with client(console_app()) as owner:
        items, _ = await pages(owner)
        assert {row["who"] for row in items} == {agent_name(agent) for agent in PRINCIPALS} | {"Codex, Acer: Финансы"}
        assert {row["title"] for row in items} == {"Билеты в Далат", "Входящее 77"}
        for row in items:
            for shown in (row["who"], row["title"], row["action"]):
                assert row in (await pages(owner, q=shown))[0], shown
        assert len((await pages(owner, q="Входящее 77"))[0]) == 1
        assert len((await pages(owner, q="сторож карточек"))[0]) == 1
