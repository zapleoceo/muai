"""PostgreSQL: миграция 144 и путь закрытий к владельцу. Порядок выкладки любой, накопленное не рассылается."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import asyncpg
import pytest
import pytest_asyncio
from bot_telegram import office_closures as view
from bot_telegram.office_closures import pass_once
from bot_telegram.owner_mail_worker import deliver_due
from test_finance_tables_pg import _sql, _test_url
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.owner_mail import box
from vera_shared.owner_mail.policy import Topic, last_morning
from vera_shared.room import office_closures
from vera_shared.room.office_notice import manage_notice, notice_status
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
UP = "144_office_notice_digest.sql"
DOWN = "rollback/144_office_notice_digest.down.sql"
NOW = last_morning(utc_naive_now())  # 08:00 for the owner, never in the future
YESTERDAY = NOW - timedelta(hours=2)
SINCE = datetime.now(UTC) - timedelta(days=9)


@pytest_asyncio.fixture
async def conn(pg_schema_reset):
    url = _test_url()
    await close_engine()
    engine = await init_engine(url)
    link = await asyncpg.connect(url.replace("postgresql+asyncpg:", "postgresql:", 1))
    try:
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await link.execute("DROP TABLE IF EXISTS office_notice_permits; DROP TABLE IF EXISTS office_notice")
        await link.execute(_sql("065_office_notice.sql"))
        yield link
    finally:
        await link.execute("DROP TABLE IF EXISTS office_notice CASCADE; "
                           "DROP FUNCTION IF EXISTS office_notice_on_done CASCADE; "
                           "DROP TABLE IF EXISTS schema_migrations")
        async with engine.begin() as db:
            await pg_schema_reset(db)
        await link.close()
        await close_engine()


async def close(key, result=None, *, owner=False, at=YESTERDAY):
    """A card closed the way `release` does it: the status and the event in one transaction."""
    async with get_session() as db:
        if await db.get(RoomTaskRow, ("main", key)) is None:
            db.add(RoomTaskRow(room="main", task_id=key, title=f"PRM-15: задача {key}", status="done",
                               project="Vera", refs=[], created_by="office_dashboard" if owner else "claude"))
            if owner:
                db.add(Item(kind="office_pm", id=key, body={"by_owner": True, "title": key, "goal": key}))
            await db.flush()
        event = RoomTaskEventRow(room="main", task_id=key, kind="done", agent="claude", at=at,
                                 data={"owner_result": result} if result else {})
        db.add(event)
        await db.flush()
        return event.id


async def states(conn):
    return dict(await conn.fetch("SELECT task_id, state FROM office_notice ORDER BY task_id"))


async def sent(now=NOW):
    send = AsyncMock(side_effect=range(100, 200))
    await deliver_due(send, now)
    return [call.args[0] for call in send.await_args_list]


async def test_migration_first_closes_the_backlog_and_keeps_what_comes_later(conn):
    await close("old", owner=True)
    await conn.execute(_sql(UP))
    assert await states(conn) == {"old": "closed"}
    assert await conn.fetchval("SELECT reason FROM office_notice WHERE task_id='old'")
    await close("between", "Готово", owner=True, at=NOW)  # the old bot is still running
    await office_closures.mark_started(NOW)
    assert await states(conn) == {"old": "closed", "between": "pending"}
    tomorrow = NOW + timedelta(days=1)
    await pass_once(SINCE, tomorrow)
    letters = await sent(tomorrow)
    assert len(letters) == 1 and "Готово" in letters[0]


async def test_code_first_waits_for_the_migration_and_loses_nothing(conn):
    await close("old", owner=True, at=YESTERDAY - timedelta(days=1))
    await office_closures.mark_started(YESTERDAY - timedelta(hours=1))
    await close("new", "Готово", owner=True)
    await pass_once(SINCE, NOW)
    assert await states(conn) == {"old": "pending", "new": "pending"} and not await sent()
    await conn.execute(_sql(UP))
    assert await states(conn) == {"old": "closed", "new": "pending"}
    await pass_once(SINCE, NOW)
    letters = await sent()
    assert len(letters) == 1 and "Готово" in letters[0]


async def test_direct_order_renders_authored_links_once_in_the_outbox(conn):
    await conn.execute(_sql(UP))
    await close("order", "Откройте [отчёт](https://example.org/results?year=2026&lang=ru).", owner=True)
    await pass_once(SINCE, NOW)
    send = AsyncMock(return_value=77)
    await deliver_due(send, NOW)
    send.assert_awaited_once()
    html, plain = send.await_args.args
    assert '<a href="https://example.org/results?year=2026&amp;lang=ru">отчёт</a>' in html
    assert "#task:main:order" in html and "Откройте отчёт." in plain and "https://" not in plain
    assert not await sent()


async def test_only_direct_orders_are_sent(conn):
    await conn.execute(_sql(UP))
    order = await close("order", "Счёт оплачен", owner=True)
    await close("a", "Письма открываются быстрее")
    await close("b")
    await close("today", "Это завтра", at=last_morning(NOW))
    await asyncio.gather(*(office_closures.sort_closures(SINCE, NOW, view.done_html) for _ in range(2)))
    await pass_once(SINCE, NOW)
    await pass_once(SINCE, NOW)
    assert await states(conn) == {"order": "queued", "a": "closed", "b": "closed", "today": "closed"}
    first, = await sent()
    assert "Счёт оплачен" in first and "#task:main:order" in first
    assert not await sent()
    status = await notice_status("order")
    assert (status["event_id"], status["state"], status["message_id"]) == (order, "sent", 100)
    for hours in (15, 18):  # Neither night nor the next morning may release the backlog.
        await pass_once(SINCE, NOW + timedelta(hours=hours))
        assert not await sent(NOW + timedelta(hours=hours))
    tomorrow = NOW + timedelta(days=1)
    await pass_once(SINCE, tomorrow)
    assert not await sent(tomorrow)


async def test_restart_between_the_record_and_the_send(conn):
    """The letter and the state of the closure are one transaction: a failed write leaves the closure waiting."""
    await conn.execute(_sql(UP))
    await close("order", "Готово", owner=True)

    def broken(_card):
        raise RuntimeError("synthetic")

    with pytest.raises(RuntimeError):
        await office_closures.sort_closures(SINCE, NOW, broken)
    assert await states(conn) == {"order": "pending"} and not await sent()
    assert await office_closures.sort_closures(SINCE, NOW, view.done_html) == 1
    assert await office_closures.sort_closures(SINCE, NOW, view.done_html) == 0
    assert len(await sent()) == 1 and not await sent()


async def test_two_bots_never_take_one_letter(conn):
    async with get_session() as db:
        for number in range(6):
            await box.post(db, f"k{number}", Topic.ALARM, f"k{number}", NOW)
    taken = await asyncio.gather(*(box.claim(NOW) for _ in range(6)))
    keys = [mail.key for mail in taken if mail]
    assert keys and len(keys) == len(set(keys))


async def test_internal_card_closed_again_stays_silent(conn):
    await conn.execute(_sql(UP))
    await close("a", "Первый итог")
    await office_closures.sort_closures(SINCE, NOW, view.done_html)
    again = await close("a", "Второй итог")
    assert await states(conn) == {"a": "pending"}
    await pass_once(SINCE, NOW)
    assert not await sent()
    assert await states(conn) == {"a": "closed"}
    assert (await notice_status("a"))["event_id"] == again


async def test_upgrade_retires_existing_digest_and_keeps_a_pending_order(conn):
    await conn.execute(_sql(UP))
    await close("legacy")
    await close("queued")
    await close("order", "Готово", owner=True)
    await conn.execute("UPDATE office_notice SET state='digest' WHERE task_id='legacy'")
    await conn.execute("UPDATE office_notice SET state='queued',mail_key='digest:1' WHERE task_id='queued'")
    async with get_session() as db:
        db.add(Item(kind=box.KIND, id="digest:1", body={
            "topic": "closure", "state": "pending", "at": NOW.isoformat(), "attempts": 0,
            "html": "Старый список", "plain": "Старый список",
        }))
    await office_closures.mark_started(NOW)
    await office_closures.mark_started(NOW)
    await pass_once(SINCE, NOW)
    assert await states(conn) == {"legacy": "closed", "queued": "closed", "order": "queued"}
    letters = await sent()
    assert len(letters) == 1 and "Готово" in letters[0]


async def test_held_closure_is_still_silent(conn):
    await conn.execute(_sql(UP))
    event = await close("a", "Итог")
    await manage_notice(agent="dot", task_id="a", event_id=event, action="hold", result="", check="",
                        start="", spent="")
    await pass_once(SINCE, NOW)
    assert await states(conn) == {"a": "closed"} and not await sent()


async def test_rollback_and_the_migration_again(conn):
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY)")
    await conn.execute(_sql(UP))
    await conn.execute("INSERT INTO schema_migrations VALUES ('144_office_notice_digest') ON CONFLICT DO NOTHING")
    await close("order", "Готово", owner=True)
    await close("a", "Итог")
    await office_closures.sort_closures(SINCE, NOW, view.done_html)
    await conn.execute(_sql(DOWN))
    assert await states(conn) == {"order": "unknown", "a": "pending"}
    assert await conn.fetchval("SELECT count(*) FROM schema_migrations WHERE version LIKE '144%'") == 0
    await close("b", "Ещё один")
    await pass_once(SINCE, NOW)  # the new code over the old table sends nothing
    assert (await states(conn))["b"] == "pending"
    await conn.execute(_sql(UP))
    assert set((await states(conn)).values()) == {"unknown", "closed"}
