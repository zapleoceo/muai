"""Owner requests use authored results; a done event alone never sends anything."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_notice_worker
from bot_telegram.office_closures import done_html
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import tasks
from vera_shared.room.office_closures import Card
from vera_shared.room.office_notice import _report
from vera_shared.room.office_report import owner_result_text, task_link
from vera_shared.room.office_source import task_original_link
from vera_shared.room.task_events import list_events
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.chat_echo import visible_text

RESULT = "В Офисе документы открываются прямо в карточке. Больше не нужно искать их в почте."


@pytest.mark.parametrize("bad", [
    "", "Готово!", "Результат №15809 AI Broker CI/CD успешный, прод проверен",
    "Обновили бота PR #393", "Сборка 65ea02b1", "Тесты\nуспешны", "X" * 200_001,
    "Смена пароля password=supersecret", "Проверить https://example.invalid",
    "Откройте [сводку](http://example.org)", "Откройте [сводку](javascript:alert(1))",
    "Откройте [сводку](https://user@example.org)", "Откройте [сводку](https://user:password@example.org)",
    'Откройте [сводку](https://example.org/")', "Откройте [сводку](https://example.org:8080)",
    "Откройте [сводку](https://localhost)", "Откройте [сводку](https://10.0.0.1)",
    "Откройте [сводку](https://reports.internal)", "Откройте [сводку](https://example.org/%0a)",
    "Откройте [сводку](https://example.org/?token=secret)", "Итог [PR #77](https://example.org)",
    "Откройте [сводку](https://github.com/org/repo/pull/12)", "Откройте [ ](https://example.org)",
    "Откройте [example.org](https://example.org)", "Откройте [сводку](https://example.org) https://example.org",
    "Откройте [сводку](https://example.org/%70ull/33)", "Откройте [сводку](https://example.org/a%23%00)",
    "Откройте [сводку](https://example.org/%ff)", "Откройте [сводку](https://example.org/?a=%GG)",
    "[Готово](https://example.org)", "Откройте [сводку](https://example.org) и посмотрите CI.",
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


def test_report_preserves_the_exact_approved_destination():
    result = "Заказ доступен в [истории покупок](https://example.org/orders?p=2&sort=date)."
    assert _report(result, result) == "✅ " + result
    with pytest.raises(ValueError, match="exact owner_result"):
        _report(result.replace("p=2", "p=3"), result)


def test_link_activates_only_in_authored_result_and_never_in_a_card_title():
    words = "Документ доступен в [архиве](https://example.org/a)."
    html = done_html(Card("t", words, authored=True))
    assert '<a href="https://example.org/a">архиве</a>' in html
    assert "Документ доступен в архиве." in visible_text(html)
    assert "https://" not in visible_text(html)
    assert done_html(Card("t", words)).count("<a ") == 1


@pytest.mark.asyncio
async def test_approved_notice_keeps_both_technical_destinations(monkeypatch):
    words = "Документ доступен в [архиве](https://example.org/a)."
    now = datetime.now(UTC)
    original = "https://t.me/c/123/17"
    row = (5, _report(words, words), now + timedelta(minutes=1), "t", original, 12)
    monkeypatch.setattr(office_notice_worker, "claim_notice", AsyncMock(return_value=row))
    settle = AsyncMock()
    monkeypatch.setattr(office_notice_worker, "settle_notice", settle)
    send = AsyncMock(return_value=22)
    assert await office_notice_worker.send_next_notice(send, now)
    send.assert_awaited_once()
    html, plain = send.await_args.args
    assert f'href="{original}"' in html and f'href="{task_link("t")}"' in html
    assert visible_text(html) == "✅ Документ доступен в архиве.\n\n№12 · Исходное сообщение"
    assert "example.org" not in plain and task_link("t") in plain and original in plain
    settle.assert_awaited_once_with(5, "sent", 22)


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
