"""Owner requests use authored results; a done event alone never sends anything."""
from __future__ import annotations

import pytest
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks
from vera_shared.room.office_notice import _report
from vera_shared.room.office_report import owner_result_text, task_link
from vera_shared.room.office_source import task_original_link
from vera_shared.room.task_events import list_events
from vera_shared.timeutil import utc_naive_now

RESULT = "В Офисе документы открываются прямо в карточке. Больше не нужно искать их в почте."


@pytest.mark.parametrize("bad", [
    "", "Готово!", "Результат №15809 AI Broker CI/CD успешный, прод проверен",
    "Обновили бота PR #393", "Сборка 65ea02b1", "Тесты\nуспешны", "X" * 501,
    "Смена пароля password=supersecret", "Проверить https://example.invalid",
])
def test_reject_technical_or_unsafe_summary_without_sending_fragments(bad):
    with pytest.raises(ValueError):
        owner_result_text(bad)


def test_manual_result_preserves_the_agent_words_and_all_limitations():
    detail = "Оплата не прошла. Как проверить — откройте историю списаний за 12 декабря."
    assert _report(detail, detail) == "✅ " + detail
    assert _report(detail, None) == "✅ " + detail
    with pytest.raises(ValueError):
        _report("Оплата прошла.", detail)
    assert task_link("item/1", "a:b").endswith("#task:a%3Ab:item%2F1")


@pytest.mark.asyncio
async def test_only_closing_executor_sets_result_separate_from_technical_record(sqlite_db):
    task = await tasks.claim(room="main", task_id="T", agent="dot", lease_seconds=90)
    key = {"room": "main", "task_id": "T", "agent": "dot", "fencing_token": task["fencing_token"]}
    with pytest.raises(ValueError):
        await tasks.release(**key, status="open", owner_result=RESULT)
    with pytest.raises(ValueError):
        await tasks.release(**key, status="done", owner_result="CI/CD прошёл")
    await tasks.release(**key, status="done", owner_result=RESULT, note="CI/CD #400, prod 83d3cbca")
    async with sqlite_db() as db:
        [closed] = await list_events(db, room="main", task_id="T", kinds=("done",))
        assert closed["data"] == {"status": "done", "owner_result": RESULT}
        assert closed["text"] == "CI/CD #400, prod 83d3cbca" and closed["agent"] == "dot"
        assert (await db.get(RoomTaskRow, ("main", "T"))).note == closed["text"]


@pytest.mark.asyncio
async def test_ref_links_only_one_visible_provider_original_in_the_office(sqlite_db):
    async with sqlite_db() as db:
        db.add(EventRow(id=17, source="telegram", source_event_id="tg:-1000000000123:17",
                        metadata_={"chat_id": -1000000000123, "chat_type": "channel",
                                   "chat_kind": "group", "msg_id": 17},
                        occurred_at=utc_naive_now(), account="userbot", triage_status="done"))
        await db.flush()
        refs = [{"kind": "event", "ref": "17"}]
        assert await task_original_link(db, "main", "demo", refs) == "https://t.me/c/123/17"
        assert await task_original_link(db, "private", "demo", refs) is None
        assert await task_original_link(db, "main", "vera-inbox-9", refs) is None
        assert await task_original_link(db, "main", "demo", [{"kind": "url", "ref": "https://t.me/c/123/17"}]) is None
