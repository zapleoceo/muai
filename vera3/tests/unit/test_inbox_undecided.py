"""«Ждут решения»: только сообщения без решения; карточки Офиса живут на доске «Задачи»."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console.inbox import feed, marks
from dashboard.console.queue_view import queue_view
from dashboard.console.studio_team import state as st
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure
from vera_shared.db.models_console import ConsoleStudioItemRow as Kv
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.clarification import request_clarification
from vera_shared.inbox.wake import FAILED
from vera_shared.room import tasks
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def message(n, reaction="needs_owner", *, status="decided", decision="memory", task=None, **kw):
    """Событие, квитанция и её копия: в PostgreSQL копию пишет триггер 091."""
    body = {"id": str(n), "decision": decision, "reason": "Проверка", "task_id": task,
            "dispatcher_reaction": reaction}
    return [event(n, **kw), Kv(kind=repo.RECEIPT, id=str(n), body=body),
            InboxItemRow(source_kind="event", source_ref=str(n), status=status, task_id=task,
                         kv_receipt=body, steps=[])]


def card(key, *refs):
    return RoomTaskRow(room="main", task_id=key, title=key, created_by="agent", status="open", project="personal",
                       refs=[{"kind": "event", "ref": ref} for ref in refs])


async def undecided(**kw):
    page = await feed.inbox(kw.pop("source", ""), "undecided", kw.pop("q", ""), kw.pop("before", ""), **kw)
    return [row["id"] for row in page["items"]], page


async def seed(db):
    old = utc_naive_now() - timedelta(days=30)
    await add(db, *message(1), *message(2, task="vera-inbox-2"), *message(3, status="closed"),
              *message(4, None, status="deciding", decision="pending"), *message(5, "no_action"), event(6),
              *message(7, project="itstep"), *message(8), *message(9), *message(10, "reply_needed", at=old),
              card("vera-inbox-2", "2"), card("vera-inbox-8"), card("development", "9"))
    async with db() as s:
        assert await request_clarification(s, 6, "Какой срок согласовать?")


async def test_only_messages_without_a_decision_are_counted_and_listed(sqlite_db):
    await seed(sqlite_db)
    ids, page = await undecided()
    assert ids == ["6", "4", "1", "10"]
    assert page["counts"]["undecided"] == 4
    assert page["counts"]["pending_undecided"] == 1
    assert page["counts"]["waiting_decision"] == 3
    assert {row["id"]:row["undecided_kind"] for row in page["items"]} == {
        "6": "waiting", "4": "pending", "1": "waiting", "10": "waiting"}
    assert not any(row["task"] for row in page["items"])
    assert next(row for row in page["items"] if row["id"] == "6")["clarification"]["event_id"] == "6"

    history = await feed.inbox("", "history", "", "")
    rows = {row["id"]: row for row in history["items"]}
    assert set(rows) == {str(n) for n in range(1, 11)}
    assert rows["2"]["task"]["task_id"] == "vera-inbox-2"
    assert rows["2"]["mark"]["reaction"] == "needs_owner"
    assert history["counts"]["undecided"] == 4


async def test_one_number_for_the_tab_and_the_list(sqlite_db):
    """Смешанный набор: карточки, реакции, вопрос, закрытые, незавершённый остаток. Сумма двух подгрупп совпадает с общим числом."""
    await configure()
    now = utc_naive_now()
    await st.put("inbox", "recovery", {"since": jobs.stamp(now)})
    await seed(sqlite_db)
    await add(sqlite_db, event(11, received_at=now - timedelta(seconds=1)), *message(12, "security_alert"))
    await st.put(repo.RECEIPT, "11", {"decision": "pending", "reason": "Ожидает разбора"})
    ids, page = await undecided()
    assert set(ids) == {"1", "4", "6", "10", "11", "12"}
    assert page["counts"]["undecided"] == len(ids) and page["undecided_more"] is False
    assert page["counts"]["pending_undecided"] + page["counts"]["waiting_decision"] == len(ids)
    assert "waiting" not in page["sla"]


@pytest.mark.parametrize("cut", [False, True])
async def test_limit_of_the_selection_is_not_silent(sqlite_db, monkeypatch, cut):
    monkeypatch.setattr(marks, "UNDECIDED_LIMIT", 3 - cut)
    await add(sqlite_db, *message(1), *message(2), *message(3))
    ids, page = await undecided()
    assert len(ids) == page["counts"]["undecided"] == 3 - cut
    assert page["undecided_more"] is cut


@pytest.mark.parametrize("cut", [False, True])
async def test_limit_of_the_backlog_is_not_silent(sqlite_db, monkeypatch, cut):
    monkeypatch.setattr(feed, "BACKLOG_LIMIT", 3 - cut)
    now = utc_naive_now()
    await st.put("inbox", "config", {"unified_since": jobs.stamp(now - timedelta(days=2))})
    await st.put("inbox", "recovery", {"since": jobs.stamp(now - timedelta(days=1))})
    at = now - timedelta(hours=1)
    await add(sqlite_db, *(event(n, received_at=at, at=at) for n in (1, 2, 3)))
    ids, page = await undecided()
    assert len(ids) == page["counts"]["undecided"] == 3 - cut
    assert page["undecided_more"] is cut


async def test_search_filters_and_paging_use_the_same_selection(sqlite_db, monkeypatch):
    await seed(sqlite_db)
    assert (await undecided(q="private 4"))[0] == ["4"]
    assert (await undecided(q="№10"))[0] == ["10"]
    assert (await undecided(q="№2"))[0] == []
    assert (await undecided(source="gmail"))[0] == []
    assert (await undecided(source="office"))[0] == []
    assert (await undecided(reaction="reply_needed"))[0] == ["10"]
    monkeypatch.setattr(feed, "PAGE", 1)
    for oldest, expected in ((False, ["6", "4", "1", "10"]), (True, ["10", "1", "4", "6"])):
        seen, before = [], ""
        while True:
            ids, page = await undecided(before=before, oldest=oldest)
            assert page["counts"]["undecided"] == 4
            seen += ids
            before = page["next"]
            if not before:
                break
        assert seen == expected


async def test_project_scope_applies_to_the_counter(sqlite_db):
    await add(sqlite_db, *message(1, project="muai"), *message(2, project="other"))
    ids, page = await undecided(project="Vera")
    assert ids == ["1"] and page["counts"]["undecided"] == 1
    ids, page = await undecided(project="-")
    assert not ids and not page["counts"]["undecided"]


async def test_unfinished_input_from_the_backlog_is_included(sqlite_db):
    await configure()
    now = utc_naive_now()
    await st.put("inbox", "recovery", {"since": jobs.stamp(now)})
    await add(sqlite_db, event(1, received_at=now - timedelta(seconds=1)))
    await st.put(repo.RECEIPT, "1", {"decision": "pending", "reason": "Ожидает разбора"})
    ids, page = await undecided()
    assert ids == ["1"] and page["counts"]["undecided"] == 1


async def test_live_dispatch_without_receipt_is_pending_even_after_source_triage(sqlite_db):
    await configure()
    now = utc_naive_now()
    await st.put("inbox", "recovery", {"since": jobs.stamp(now - timedelta(hours=1))})
    await add(sqlite_db, *(event(n, received_at=now - timedelta(minutes=3)) for n in (1, 2, 4)),
              *(InboxItemRow(source_kind="event", source_ref=str(n), status="deciding", steps=[]) for n in (1, 2)),
              *message(3, "reply_needed", at=now - timedelta(days=3)),
              InboxItemRow(source_kind="event", source_ref="4", status="new", job_state=FAILED, steps=[]))
    for n in (1, 2):
        await st.put(jobs.INPUT, str(n), {"state": "queued", "fence": f"lease-{n}",
                                          "due": jobs.stamp(now + timedelta(minutes=5))})
    await st.put(jobs.INPUT, "4", {"state": FAILED, "manual_review": True})
    unfinished, _ = await feed.recovery.unfinished_ids(feed.BACKLOG_LIMIT)
    assert unfinished == {4}
    found, processing, _ = await marks.undecided_ids(set())
    assert found == {1, 2, 3, 4}
    assert processing == {1, 2}
    async with sqlite_db() as db:
        assert await request_clarification(db, 2, "Какой срок согласовать?")

    ids, page = await undecided()
    assert set(ids) == {"1", "2", "3", "4"}
    assert page["counts"]["pending_undecided"] == 2
    assert page["counts"]["waiting_decision"] == 2
    assert {row["id"]: row["undecided_kind"] for row in page["items"]} == {
        "1": "pending", "2": "waiting", "3": "waiting", "4": "pending"}


async def test_cards_do_not_raise_the_counter_and_stay_in_tasks(sqlite_db):
    waiting = card("waiting")
    waiting.waiting_until = utc_naive_now() + timedelta(hours=2)
    waiting.waiting_reason = "Тестовая причина"
    await add(sqlite_db, card("development"), waiting)
    await tasks.claim(room="main", task_id="paused", agent="codex", lease_seconds=36000,
                      session="fixture", title="paused")
    await pause_by_owner(room="main", task_id="paused", reason="Тестовая пауза")
    names = {"development", "waiting", "paused"}
    ids, page = await undecided()
    assert not ids and page["counts"]["undecided"] == 0
    assert page["counts"]["open"] == 3
    assert {row.task_id for row in (await queue_view("active")).items} == names
    async with client(console_app()) as api:
        url = "/console/api/inbox"
        messages = (await api.get(url, params={"cards": "0"})).json()
        everything = (await api.get(url)).json()
        assert (await api.get(url, params={"decision": "undecided"})).status_code == 200
        assert (await api.get(url, params={"decision": "invalid"})).status_code == 422
        working = (await api.get(url, params={"decision": "open", "cards": "0"})).json()
    assert not messages["items"] and messages["counts"]["action"] == 0
    assert {row["task"]["task_id"] for row in everything["items"]} == names
    assert everything["counts"]["action"] == 3
    assert messages["counts"]["open"] == everything["counts"]["open"] == len(working["items"]) == 3


async def test_failed_reading_of_alarms_leaves_the_feed_open(sqlite_db, monkeypatch, caplog):
    await add(sqlite_db, *message(1))
    monkeypatch.setattr(feed, "undelivered_alarms", AsyncMock(side_effect=RuntimeError("synthetic")))
    page = await feed.inbox("", "history", "", "")
    assert len(page["items"]) == 1 and page["alarms"] == []
    assert "undelivered alarms not read" in caplog.text

async def test_classified_reply_waits_are_not_a_dispatch_queue(sqlite_db):
    old = utc_naive_now() - timedelta(days=3)
    await add(sqlite_db, *(row for n in range(1, 12) for row in message(n, "reply_needed", at=old)))
    ids, page = await undecided()
    assert len(ids) == 11
    assert page["counts"]["pending_undecided"] == 0
    assert page["counts"]["waiting_decision"] == 11
    assert {row["undecided_kind"] for row in page["items"]} == {"waiting"}
    await add(sqlite_db, *message(12, None, status="deciding", decision="pending", at=old))
    _, page = await undecided()
    assert page["counts"]["pending_undecided"] == 1
    assert page["counts"]["waiting_decision"] == 11


async def test_office_inbox_matches_first_page_without_loading_the_full_feed(sqlite_db, monkeypatch):
    await seed(sqlite_db)
    _, page = await undecided(cards=False)
    for name in ("_office", "_enrich", "tiles", "_alarms"):
        monkeypatch.setattr(feed, name, AsyncMock(side_effect=AssertionError(name)))
    async with client(console_app()) as api:
        url = "/console/api/inbox"
        params = {"decision": "undecided", "cards": "0", "office": "1"}
        compact = (await api.get(url, params=params)).json()
        assert set(compact) == {"counts", "items", "sla", "undecided_more", "etag"}
        fields = ("event_number", "title", "source", "at", "undecided_kind")
        assert compact["items"] == [{k: m[k] for k in fields} for m in page["items"]]
        assert compact["counts"] == {k: page["counts"][k] for k in (
            "undecided", "pending_undecided", "waiting_decision")}
        assert compact["undecided_more"] == page["undecided_more"]
        assert compact["sla"] == page["sla"]
        same = await api.get(url, params={**params, "since": compact["etag"]})
        assert same.json() == {"unchanged": True, "etag": compact["etag"]}
        for other in ({"q": "test"}, {"cards": "1"}, {"decision": "history"}, {"project": "itstep"}):
            assert (await api.get(url, params={**params, **other})).status_code == 422
