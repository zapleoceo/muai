"""Ждущие карточки проверяются пачкой: число запросов не растёт с их числом, а возвращаются те же и в том же порядке."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard import ci_waits, pm_release_wait, pm_self_pickup
from dashboard.pm_self_pickup import _free, _ready, free_ready_cards
from sqlalchemy import event as sa_event
from sqlalchemy import select
from vera_shared.db import engine as engine_mod
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import (
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
HOUR = timedelta(hours=1)
LATER, PAST = {"waiting_until": HOUR}, {"waiting_until": -HOUR}
BLOCKED = {"status": "blocked"}
DEPENDS = {"depends_on": ["done"]}
MARK = {**LATER, **DEPENDS, "waiting_reason": "depends_on=done"}
# вид карточки: поля, события (вид, текст), вернётся ли она
KINDS = {
    "timer": (LATER | {"waiting_reason": "жду окно"}, [("waiting", "жду окно")], False),
    "marked_undone": (LATER | {"depends_on": ["dep"], "waiting_reason": "depends_on=dep"}, [("waiting", "depends_on=dep")], False),
    "marked_done": (MARK, [("waiting", "depends_on=done")], True),
    "marked_done_vera": (MARK | {"project": "Vera"}, [("waiting", "depends_on=done")], True),
    "quota": (LATER | {"waiting_reason": "ждёт лимита подписки"}, [("waiting", "ждёт лимита подписки")], True),
    "expired": (PAST, [], True),
    "expired_vera": (PAST | {"project": "Vera"}, [], False),
    "expired_undone": (PAST | {"depends_on": ["dep"]}, [], False),
    "expired_hold": (PAST | {"recovery_hold": True}, [], False),
    "expired_for_owner": (PAST | {"waiting_decision_owner": "dima"}, [], False),
    "expired_paused": (PAST, [("paused", None)], False),
    "expired_review": (PAST, [("review", None)], False),
    "expired_resumed": (PAST, [("review", None), ("resumed", None)], True),
    "expired_attested": (PAST, [("delegated_attestation", None)], False),
    "expired_offered": (PAST, [], False),
    "blocked_plain": (BLOCKED, [("blocked", "нет доступа")], False),
    "blocked_undone": (BLOCKED | {"depends_on": ["dep"]}, [("blocked", "depends_on=dep")], False),
    "blocked_other": (BLOCKED | DEPENDS, [("blocked", "depends_on=done"), ("blocked", "нет доступа")], False),
    "blocked_done": (BLOCKED | DEPENDS, [("blocked", "нет доступа"), ("blocked", "depends_on=done")], True),
    "blocked_on_card": (BLOCKED | DEPENDS | {"waiting_decision_owner": "done"}, [], True),
    "blocked_answered": (BLOCKED, [], True),
}


def _card(key: str, **fields) -> RoomTaskRow:
    return RoomTaskRow(room="main", task_id=key, created_by="dot", **{
        "project": "muai", "status": "open", "auto_pickup": True, "fencing_token": 1,
        "created_at": utc_naive_now() - HOUR} | fields)


async def _seed(kinds: list[str], copies: int = 1) -> dict[str, bool]:
    now, expected = utc_naive_now(), {}
    async with get_session() as s:
        s.add_all([_card("dep"), _card("done", status="done")])
        for kind in kinds:
            fields, events, freed = KINDS[kind]
            fields = {name: now + value if name == "waiting_until" else value for name, value in fields.items()}
            for n in range(copies):
                key = f"{kind}-{n}"
                expected[key] = freed
                s.add(_card(key, **fields))
                await s.flush()
                for name, text in events:
                    s.add(RoomTaskEventRow(room="main", task_id=key, kind=name, text=text, agent="claude", fencing_token=1,
                                           at=now - HOUR))
                    await s.flush()
                if kind == "expired_offered":
                    s.add(OfficeOfferRow(offer_id=f"of_{key}", room="main", task_id=key, executor_id="x", round=1,
                                         offer_epoch=1, state="sent", expires_at=now + HOUR))
                if kind == "blocked_answered":
                    s.add(question := RoomTaskQuestionRow(
                        room="main", task_id=key, asked_by="claude", question="?", status="answered", asked_at=now - HOUR))
                    await s.flush()
                    s.add(RoomTaskAnswerRow(qid=question.qid, text="да", answered_by="dima", answered_at=now))
        await s.flush()
        s.add(RoomTaskEventRow(room="main", task_id="done", kind="done", agent="claude", at=now))
    return expected


@pytest.fixture(autouse=True)
def no_ci_pause(monkeypatch):
    monkeypatch.setattr(ci_waits, "_asked", {})
    monkeypatch.setattr(pm_release_wait, "_checked_at", None)


async def _queries(now) -> tuple[list[str], int]:
    seen: list[str] = []
    pm_release_wait._checked_at = None  # выпуск сверяется раз в пять минут, а здесь входит в каждый подсчёт

    def note(conn, cursor, statement, *_):
        seen.append(statement)

    target = engine_mod._engine.sync_engine
    sa_event.listen(target, "before_cursor_execute", note)
    try:
        return await free_ready_cards(now), len(seen)
    finally:
        sa_event.remove(target, "before_cursor_execute", note)


async def test_reads_do_not_grow_with_waiting_cards(sqlite_db):
    waiting = [kind for kind, (_, _, freed) in KINDS.items() if not freed]
    await _seed(waiting)
    freed, few = await _queries(utc_naive_now())
    assert freed == []
    async with get_session() as s:
        s.add_all([_card(f"more-{n}", waiting_until=utc_naive_now() + HOUR, waiting_reason="жду окно") for n in range(30)])
        s.add_all([_card(f"stuck-{n}", status="blocked", depends_on=["dep"]) for n in range(30)])
        s.add_all([_card(f"other-{n}", status="blocked", depends_on=["done"]) for n in range(30)])
    freed, many = await _queries(utc_naive_now())
    assert freed == [] and many == few <= 20


async def test_the_same_cards_return_in_the_same_order(sqlite_db):
    """Отбор пачкой сверяется с проверкой каждой карточки под блокировкой. Вышедший срок чужого проекта ведёт PM."""
    expected, now = await _seed(list(KINDS), copies=2), utc_naive_now()
    async with get_session() as s:
        rows = list(await s.scalars(select(RoomTaskRow).where(
            RoomTaskRow.task_id.in_(expected)).order_by(RoomTaskRow.task_id)))
    chosen = await _ready(rows, now)
    one_by_one = [row.task_id for row in rows if await _free("main", row.task_id, now)]
    assert one_by_one == sorted(key for key, freed in expected.items() if freed)
    assert chosen == [row.task_id for row in rows if row.task_id in one_by_one or row.task_id.startswith("expired_vera")]


async def test_pass_returns_every_ready_card_in_order(sqlite_db):
    expected = await _seed(list(KINDS), copies=2)
    assert await free_ready_cards(utc_naive_now()) == sorted(key for key, freed in expected.items() if freed)


async def test_unreadable_batch_falls_back_to_single_cards(sqlite_db, monkeypatch):
    await _seed(["expired", "timer"], copies=2)
    read = pm_self_pickup.attention_map

    async def broken(db, rows, now):
        if len(rows) > 1:
            raise KeyError("at")
        return await read(db, rows, now)

    monkeypatch.setattr(pm_self_pickup, "attention_map", broken)
    assert await free_ready_cards(utc_naive_now()) == ["expired-0", "expired-1"]
