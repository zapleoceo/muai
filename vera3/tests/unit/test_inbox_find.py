from datetime import timedelta

import pytest
from dashboard.console.inbox import feed
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def test_open_inbox_search_keeps_unclaimed_requests(sqlite_db, monkeypatch):
    monkeypatch.setattr(feed, "PAGE", 1)
    now = utc_naive_now()
    incoming = event(627542, project="veranda", at=now-timedelta(days=1),
                     meta={"chat_username": "PublicExample", "msg_id": 17})
    incoming.content_text = "Author: Alex\nChat: Cafe\n---\nподробности в исходном сообщении"
    await add(
        sqlite_db,
        incoming,
        event(627543, project="other", at=now),
        RoomTaskRow(room="main", task_id="vera-inbox-627542", status="open", created_by="t",
                    title="Контакты аренды транспорта", project="veranda",
                    created_at=now-timedelta(days=1)),
        RoomTaskRow(room="main", task_id="vera-inbox-627543", status="open", created_by="t",
                    title="Другое обращение", project="other", created_at=now),
    )
    response = await feed.inbox("", "open", "№627542", "")
    [item] = response["items"]
    assert item["id"] == "office:main:vera-inbox-627542"
    assert item["event_number"] == "627542" and item["task"]["group"] == "unclaimed"
    assert item["origin"]["channel"] == "telegram"
    assert item["origin"]["url"] == "https://t.me/PublicExample/17"
    assert "Alex" in item["origin"]["party"]
    assert (await feed.inbox("", "unclaimed", "аренды транспорта", ""))["items"] == [item]
    assert (await feed.inbox("", "open", "подробности", ""))["items"] == [item]
    assert not (await feed.inbox("", "open", "627542", "", project="other"))["items"]
    assert {"veranda", "other"} <= set(response["projects"])
    assert (await feed.inbox("", "open", "", "", project="veranda"))["items"] == [item]
    newest = await feed.inbox("", "open", "", "")
    oldest = await feed.inbox("", "open", "", "", oldest=True)
    assert newest["items"][0]["event_number"] == "627543"
    assert oldest["items"] == [item]
    next_page = await feed.inbox("", "open", "", oldest["next"], oldest=True)
    assert next_page["items"][0]["event_number"] == "627543"
    assert next_page["next"] is None


async def test_oldest_first_message_cursor_has_no_duplicates(sqlite_db, monkeypatch):
    monkeypatch.setattr(feed, "PAGE", 1)
    now = utc_naive_now()
    await add(sqlite_db, *(event(i, at=now, source="gmail") for i in (3, 1, 2)))
    cursor, found = "", []
    for _ in range(3):
        result = await feed.inbox("gmail", "history", "", cursor, oldest=True)
        [item] = result["items"]
        found.append(item["event_number"])
        cursor = result["next"]
    assert found == ["1", "2", "3"]
    assert cursor is None
