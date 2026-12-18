"""Собственный отчёт о закрытии, вернувшийся входящим, не открывает карточку.

Совпадение только по журналу доставки: аккаунт, личный чат с ботом, бот и номер сообщения.
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard.console.inbox import dispatch, echo, repo, worker
from dashboard.console.studio_team import state as st
from sqlalchemy import select, text
from test_inbox_dispatch import add, event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

ACCOUNT, BOT = 555, 85
DONE = "✅ Исправить входящие\nРезультат: готово\nЯк перевірити: открыть Входящие"


async def journal(db, *, state="sent", message_id=2686, account=ACCOUNT, bot=BOT, chat=None, sent_at=None):
    async with db() as s:
        await s.execute(text("CREATE TABLE IF NOT EXISTS office_notice (event_id integer PRIMARY KEY, "
                             "task_id text, state text, body text, message_id integer, account_id integer, "
                             "chat_id integer, bot_id integer, sent_at timestamp)"))
        await s.execute(text("INSERT INTO office_notice (event_id,task_id,state,body,message_id,account_id,chat_id,"
                             "bot_id,sent_at) VALUES (1,'t',:s,:b,:m,:a,:c,:bot,:at)"),
                        {"s": state, "b": DONE, "m": message_id, "a": account, "c": chat or account, "bot": bot,
                         "at": sent_at or utc_naive_now()})
        await s.commit()


def msg(n, *, sender=BOT, chat=BOT, account=ACCOUNT, msg_id=2686, at=None, **extra):
    return event(n, meta={"sender_id": sender, "chat_id": chat, "account_id": account, "msg_id": msg_id, **extra},
                 at=at or utc_naive_now())


async def verdicts(db, *rows):
    await add(db, *rows)
    return {r["id"]: await echo.own_echo(r) for r in await repo.events()}


async def test_exact_tuple_is_echo(sqlite_db):
    await journal(sqlite_db)
    assert await verdicts(sqlite_db, msg(1)) == {1: "echo"}


async def test_negative_cases_go_to_agent(sqlite_db):
    await journal(sqlite_db)
    got = await verdicts(
        sqlite_db,
        msg(1, account=777),                 # тот же номер в другом подключённом аккаунте
        msg(2, chat=999),                    # не личный чат с этим ботом
        msg(3, sender=86, chat=86),          # другой бот из того же списка
        msg(4, forwarded=True),              # пересланная копия
        msg(5, msg_id=2687),                 # другой номер сообщения
        event(6, meta={"sender_id": BOT, "chat_id": BOT, "msg_id": 2686}))  # аккаунт неизвестен
    assert got == {i: None for i in range(1, 7)}


async def test_early_event_waits_only_for_same_target_and_window(sqlite_db):
    now = utc_naive_now()
    await journal(sqlite_db, state="sending", message_id=None, sent_at=now)
    got = await verdicts(
        sqlite_db,
        msg(1, msg_id=3000),                              # раньше квитанции: ждём, не решаем
        msg(2, chat=999, msg_id=3001),                    # ранний, но другой чат
        msg(3, account=777, msg_id=3002),                 # другой аккаунт
        msg(4, sender=86, chat=86, msg_id=3003),          # другой бот
        msg(5, msg_id=3004, at=now - timedelta(hours=1)),  # далеко по времени
        msg(6, msg_id=3005, forwarded=True))
    assert got == {1: "wait", 2: None, 3: None, 4: None, 5: None, 6: None}


async def test_stale_intent_expires(sqlite_db):
    await journal(sqlite_db, state="sending", message_id=None, sent_at=utc_naive_now() - timedelta(minutes=10))
    assert await verdicts(sqlite_db, msg(1)) == {1: None}


async def test_tick_skips_echo_keeps_journal_and_processes_neighbour(sqlite_db, monkeypatch):
    await worker.configure(True)
    await journal(sqlite_db)
    await add(sqlite_db, msg(1), event(2, meta={"chat_id": 8}))
    seen = []

    async def process(rows, job, lock):
        seen.extend(r["id"] for r in rows)

    monkeypatch.setattr(dispatch, "process", process)
    await worker.tick()
    assert seen == [2]
    receipt = await st.find(repo.RECEIPT, "1")
    assert receipt["decision"] == "memory" and not receipt.get("task_id")
    async with sqlite_db() as s:
        assert await s.scalar(text("SELECT state FROM office_notice")) == "sent"
        assert list(await s.scalars(select(RoomTaskRow))) == []


async def test_tick_defers_early_event_without_deciding(sqlite_db, monkeypatch):
    await worker.configure(True)
    await journal(sqlite_db, state="sending", message_id=None)
    await add(sqlite_db, msg(1, msg_id=3000))

    async def process(rows, job, lock):
        raise AssertionError("не должно уйти агенту")

    monkeypatch.setattr(dispatch, "process", process)
    await worker.tick()
    assert await st.find(repo.RECEIPT, "1") is None
