"""Входящие от приёма до подтверждения захвата."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import dispatch, feed
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import select
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.inbox import event_repo as repo
from vera_shared.room.task_open import open_task
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def event(n, *, action=True, source="telegram", meta=None, **kw):
    return EventRow(id=n, source=source, source_event_id=str(n), content_text=f"private {n}",
                    project=kw.pop("project", "personal"),
                    occurred_at=kw.pop("at", utc_naive_now()), metadata_=meta,
                    triage_status=kw.pop("status", "done"), importance=kw.pop("importance", 50),
                    triage_metadata={"topics": ["дом"], "needs_action": action}, **kw)


async def add(db, *rows):
    async with db() as s:
        s.add_all(rows)


async def test_work_and_visibility(sqlite_db):
    await add(sqlite_db, event(1, project="itstep"), event(2, status="hidden"),
              event(3, meta={"direction": "sent"}), event(4, source="gmail", account="other@itstep.org"),
              event(5, meta={"chat_id": "-1000000000022"}), event(6, source="slack"),
              event(7, status="pending"), event(8, project="news", action=False),
              ProjectMembershipRow(project="itstep", kind="chat", key="22", source="test"))
    inbox = await feed.inbox("", "", "", "")
    assert {m["id"]: m["decision"] for m in inbox["items"]} == {
        "1": "work", "4": "work", "5": "work", "6": "work", "7": "pending", "8": "noise"}
    for i in range(1, 8):
        with pytest.raises(HTTPException):
            await dispatch.enqueue(i)
    assert not await st.rows(repo.RECEIPT)


async def test_a_card_is_made_once_and_hides_the_text(sqlite_db):
    await add(sqlite_db, event(1, source="whatsapp"), event(2, source="gmail"),
              event(3, at=utc_naive_now() - timedelta(days=8)))
    task = await dispatch.enqueue(1)
    assert (await dispatch.enqueue(1)) == task and (await dispatch.enqueue(2)) != task
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", task["task_id"]))
        assert row.responsible == "Server_Dispatcher" and row.status == "open"
        assert "private" not in row.title + row.next_action
        assert {"kind": "event", "ref": "1", "excerpt": ""} in row.refs
    data = await feed.inbox("", "", "", "")
    assert data["counts"]["unclaimed"] == 2
    assert [r["id"] for r in (await feed.inbox("", "", "", data["next"]))["items"]] == ["3"]
    assert (await feed.inbox("whatsapp", "", "", ""))["items"][0]["task"]["task_id"] == task["task_id"]


async def test_keyset_and_search(sqlite_db):
    at = utc_naive_now()
    await add(sqlite_db, *(event(i, at=at) for i in range(1, 36)))
    await open_task(room="main", task_id="owner", agent="office_dashboard", title="Owner", paths=None)
    data = await feed.inbox("", "", "", "")
    next_page = await feed.inbox("", "", "", data["next"])
    assert len({m["id"] for m in data["items"] + next_page["items"]}) == 36
    assert [m["id"] for m in (await feed.inbox("", "", "private 35", ""))["items"]] == ["35"]
    with pytest.raises(HTTPException):
        await feed.inbox("", "", "", "broken")


async def test_recipient_and_fallback(sqlite_db):
    await add(sqlite_db, event(1, project="vera"), event(2, project="vera"),
              RoomMessageRow(room="main", message_id="here",
              from_agent="codex", from_session="DOT", body="here", created_at=utc_naive_now()))
    for _ in range(2):
        await dispatch.enqueue(1, automatic=True, executor="dot")
        await dispatch.enqueue(2, automatic=True, executor="pm_astra_cloud")
    async with sqlite_db() as s:
        requests = list(await s.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "request")))
        assert len(requests) == 1 and requests[0].to_agent == "codex"
        assert (await s.get(RoomTaskRow, ("main", "vera-inbox-1"))).responsible == "DOT"
        assert (await s.get(RoomTaskRow, ("main", "vera-inbox-2"))).responsible == "PM_Astra_Acer"


async def test_sparse_status_across_weeks(sqlite_db):
    await add(sqlite_db, event(1, status="pending", at=utc_naive_now()-timedelta(days=9)),
              event(2, status="archived"))
    data = await feed.inbox("", "pending", "", "")
    assert not data["items"] and data["next"]
    older = await feed.inbox("", "pending", "", data["next"])
    assert [row["id"] for row in older["items"]] == ["1"]
    assert not older["next"]


async def test_inbox_owner_delivery_and_problem_filters(sqlite_db):
    now = utc_naive_now()
    await add(sqlite_db, RoomTaskRow(room="main", created_by="dot", task_id="delivery", title="Доставка",
                                    lease_holder="vera", lease_until=now + timedelta(minutes=5),
                                    status="in_progress", responsible="Acer_Office",
                                    waiting_until=now + timedelta(minutes=3), waiting_reason="квитанция доставки"),
              RoomTaskRow(room="main", created_by="dot", task_id="blocked", title="Блокировка",
                          status="blocked", responsible="Dot", next_action="Проверить доступ"))
    active = await feed.inbox("", "open", "", "")
    assert active["counts"]["open"] == sum(active["counts"][k] for k in feed.TASK_FILTERS[1:]) == 2
    assert active["owners"] == {"Acer_Office": 1, "Dot": 1}
    pending = (await feed.inbox("", "unclaimed", "", ""))["items"][0]["task"]
    assert pending["delivery"] and pending["holder"] is None
    assert pending["responsible"] == "Acer_Office" and pending["checkpoint"]
    assert not (await feed.inbox("", "stuck", "", "", "Acer_Office"))["items"]
    stuck = await feed.inbox("", "stuck", "", "", "Dot")
    assert [m["task"]["next"] for m in stuck["items"]] == ["Проверить доступ"]
