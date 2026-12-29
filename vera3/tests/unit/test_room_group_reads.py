"""Групповые чтения пульта (ROOM-12, этап 6): тот же результат и порядок, что у чтения по карточке.

Старое чтение — копия прежних `attention_map` и `facts_of` — сверяется с новым на случайных
наборах: несколько комнат, одинаковые номера в разных комнатах, паузы владельца и агента,
снятая отсрочка, вопросы, пачка. Число запросов не зависит от числа карточек."""
from __future__ import annotations

import random
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest
import vera_shared.db.engine as engine_module
from sqlalchemy import and_, event, exists, func, select
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import (
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.room import owner_block as owner_block_module
from vera_shared.room.attention import BLOCKED, IN_REVIEW, attention
from vera_shared.room.owner_block import (
    BY_OWNER,
    fold_pauses,
    owner_block,
    parse_snooze,
    snooze_event,
    snooze_until,
)
from vera_shared.room.review_guard import REVIEW_END, SUBMISSIONS
from vera_shared.room.stall import facts_map, last_activity, stalled_tasks
from vera_shared.room.stall_rules import ACTIVE_STATUSES, StallFacts, is_stalled
from vera_shared.room.stall_scope import excluded_projects, off_board
from vera_shared.room.task_attention import _question_helpers, attention_map
from vera_shared.room.work_start import BATCH
from vera_shared.voice_help.attest_state import attestation_for

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 26, 12, 0)
ROOMS = ("main", "side", "far")
IDS = ("T1", "T2", "T3", "T4", "T5")
#: Сдача на проверку, возврат, приём и то, что её отменяет.
HAND_IN_KINDS = ("review", "review", "review", "review", "blocked", "released", "qa_submitted", "qa_rejected",
                 "qa_passed", "handoff_accept")
CONTINUE = {"by": "owner", "prior_status": "blocked", "auto_pickup": True}


def _events(rnd: random.Random) -> list[dict[str, Any]]:
    until = (NOW + timedelta(days=rnd.choice((-1, 2)))).isoformat()
    menu = [
        {"kind": "paused", "data": {"by": "owner"}}, {"kind": "resumed", "data": {"by": "owner"}},
        {"kind": "paused", "data": None}, {"kind": "resumed", "data": None},
        {"kind": "paused", "data": {"by": "claude"}},
        {"kind": "resumed", "data": {"by": "holder"}},
        {"kind": "claimed", "data": {BATCH: "b-1"}}, {"kind": "claimed", "data": {}},
        {"kind": "claimed", "data": None},
        {"kind": "watchdog_action", "data": {"action": "owner_snooze", "until": until}},
        {"kind": "watchdog_action", "data": {"action": "owner_snooze", "until": "не дата"}},
        {"kind": "watchdog_action", "data": {"action": "report"}},
        {"kind": "unblocked", "data": CONTINUE, "agent": "owner", "source_kind": "human"},
        {"kind": "unblocked", "data": {"by": "claude"}, "agent": "claude"},
        {"kind": "delegated_attestation", "data": {}}, {"kind": "progress", "data": None},
        {"kind": "question", "data": None},
        *({"kind": kind, "data": None} for kind in HAND_IN_KINDS),
    ]
    return [rnd.choice(menu) for _ in range(rnd.randint(0, 14))]


async def _seed(rnd: random.Random) -> None:
    """Карточки на части пар комната×номер; события и вопросы — и у пар без карточки."""
    at = NOW - timedelta(days=10)
    async with get_session() as s:
        for room in ROOMS:
            for task_id in IDS:
                if rnd.random() < 0.75:
                    made = NOW - timedelta(days=rnd.choice((0, 1, 3, 6)), hours=rnd.randint(0, 5))
                    s.add(RoomTaskRow(
                        room=room, task_id=task_id, title=f"{room} {task_id}", created_by="dot",
                        status=rnd.choice(("open", "open", "blocked", "blocked", "in_progress",
                                           "cancelled", "done")),
                        project="Vera", created_at=made, updated_at=made,
                        lease_holder=rnd.choice((None, None, "claude")),
                        lease_until=NOW + timedelta(minutes=rnd.choice((-5, 10))),
                        waiting_until=rnd.choice((None, None, NOW - timedelta(hours=1),
                                                  NOW + timedelta(hours=1))),
                        waiting_decision_owner=rnd.choice((None, None, "owner", "pm")),
                        recovery_hold=rnd.random() < 0.1,
                        last_progress_at=rnd.choice((None, made + timedelta(hours=1))),
                        last_progress_text=rnd.choice((None, "шаг"))))
                for ev in _events(rnd):
                    at += timedelta(minutes=1)
                    s.add(RoomTaskEventRow(room=room, task_id=task_id, at=at, kind=ev["kind"],
                                           data=ev["data"], agent=ev.get("agent", "claude"),
                                           source_kind=ev.get("source_kind")))
                for _ in range(rnd.randint(0, 2)):
                    at += timedelta(minutes=1)
                    status = rnd.choice(("open", "answered", "acked", "withdrawn"))
                    q = RoomTaskQuestionRow(room=room, task_id=task_id, question="как?",
                                            asked_by=rnd.choice(("claude", "codex")),
                                            asked_at=at, status=status)
                    s.add(q)
                    await s.flush()
                    if status != "open":
                        s.add(RoomTaskAnswerRow(qid=q.qid, text="так", answered_by="owner",
                                                answered_at=at + timedelta(seconds=30)))


def _old_handed_in():
    """Прежнее условие #929 дословно: сдача, после которой на карточке нет новостей."""
    later = aliased(RoomTaskEventRow)
    return and_(RoomTaskEventRow.kind == "review", ~exists().where(
        later.room == RoomTaskEventRow.room, later.task_id == RoomTaskEventRow.task_id,
        later.id > RoomTaskEventRow.id,
        later.kind.in_(("review", "blocked", "released", "qa_rejected", "qa_deployed", *REVIEW_END))))


async def _old_attention_map(s, rows: list[RoomTaskRow], now: datetime) -> dict:
    """Прежний `attention_map` дословно: вся история paused/resumed/claimed и отсрочек."""
    if not rows:
        return {}
    ids = [r.task_id for r in rows]
    rooms = {r.room for r in rows}
    asked_rows = (await s.execute(
        select(RoomTaskQuestionRow.room, RoomTaskQuestionRow.task_id,
               func.min(RoomTaskQuestionRow.asked_at))
        .where(RoomTaskQuestionRow.room.in_(rooms), RoomTaskQuestionRow.task_id.in_(ids),
               RoomTaskQuestionRow.status == "open")
        .group_by(RoomTaskQuestionRow.room, RoomTaskQuestionRow.task_id))).all()
    asked = {(room, tid): at for room, tid, at in asked_rows}
    helpers = await _question_helpers(s, {(r.room, r.task_id): r for r in rows})
    answered_rows = (await s.execute(
        select(RoomTaskQuestionRow.room, RoomTaskQuestionRow.task_id,
               func.min(RoomTaskAnswerRow.answered_at))
        .join(RoomTaskAnswerRow, RoomTaskAnswerRow.qid == RoomTaskQuestionRow.qid)
        .where(RoomTaskQuestionRow.room.in_(rooms), RoomTaskQuestionRow.task_id.in_(ids),
               RoomTaskQuestionRow.status == "answered")
        .group_by(RoomTaskQuestionRow.room, RoomTaskQuestionRow.task_id))).all()
    answered = {(room, tid): at for room, tid, at in answered_rows}
    events = (await s.execute(
        select(RoomTaskEventRow.room, RoomTaskEventRow.task_id, RoomTaskEventRow.kind,
               RoomTaskEventRow.at, RoomTaskEventRow.data)
        .where(RoomTaskEventRow.room.in_(rooms), RoomTaskEventRow.task_id.in_(ids),
               RoomTaskEventRow.kind.in_(("paused", "resumed", "claimed"))
               | snooze_event() | _old_handed_in())
        .order_by(RoomTaskEventRow.id))).all()
    pauses: dict = {}
    claimed: dict = {}
    batched: set = set()
    snoozed: dict = {}
    review: set = set()
    for room, tid, kind, at, data in events:
        if kind == "claimed":
            claimed[(room, tid)] = at
            (batched.add if (data or {}).get(BATCH) else batched.discard)((room, tid))
        elif kind == "review":
            review.add((room, tid))
        elif kind == "unblocked":
            snoozed.pop((room, tid), None)
        elif kind == "watchdog_action":
            snoozed[(room, tid)] = parse_snooze(data)
        else:
            pauses.setdefault((room, tid), []).append((kind, data))
    folded = {key: fold_pauses(evs) for key, evs in pauses.items()}
    paused = {key: any(st.values()) for key, st in folded.items()}
    found = {(r.room, r.task_id): attention(
        r, now, open_question_at=asked.get((r.room, r.task_id)),
        question_with=helpers.get((r.room, r.task_id), (None, None))[0],
        question_silent_since=helpers.get((r.room, r.task_id), (None, None))[1],
        paused=paused.get((r.room, r.task_id), False),
        owner_paused=folded.get((r.room, r.task_id), {}).get(BY_OWNER, False),
        snoozed_until=snoozed.get((r.room, r.task_id)),
        claimed_at=claimed.get((r.room, r.task_id)),
        answered_at=answered.get((r.room, r.task_id)),
        in_review=r.status == "blocked" and (r.room, r.task_id) in review) for r in rows}
    return found | {key: replace(found[key], batched=True) for key in batched & found.keys()}


async def _old_facts_of(s, row: RoomTaskRow, now: datetime) -> StallFacts:
    """Прежний `facts_of`: три-четыре запроса на карточку."""
    return StallFacts(
        status=row.status,
        live_lease=bool(row.lease_holder and row.lease_until and row.lease_until > now),
        owner_blocked=(await owner_block(s, row)).active,
        recovery_hold=bool(row.recovery_hold),
        attested=await attestation_for(s, row.room, row.task_id) is not None,
        waiting_until=row.waiting_until,
        last_activity=last_activity(row),
        snooze_until=await snooze_until(s, row.room, row.task_id))


async def _rows(s, rnd: random.Random) -> list[RoomTaskRow]:
    rows = list((await s.execute(select(RoomTaskRow))).scalars().all())
    rnd.shuffle(rows)
    return rows + rows[:1]  # повтор карточки в списке — как у вызывающих со склейкой списков


@contextmanager
def _counted() -> Iterator[list[str]]:
    seen: list[str] = []
    engine = engine_module._engine.sync_engine

    def _note(_conn, _cursor, statement, *_args):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", _note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", _note)


@pytest.mark.parametrize("part", [400, 2])
@pytest.mark.parametrize("seed", range(10))
async def test_group_reads_match_the_per_card_reads(sqlite_db, monkeypatch, seed, part):
    rnd = random.Random(seed)
    await _seed(rnd)
    monkeypatch.setattr(owner_block_module, "KEYS_PER_QUERY", part)
    async with get_session() as s:
        rows = await _rows(s, rnd)
        old = await _old_attention_map(s, rows, NOW)
        new = await attention_map(s, rows, NOW)
        assert list(new.items()) == list(old.items())
        facts = await facts_map(s, rows, NOW)
        assert list(facts) == list(dict.fromkeys((r.room, r.task_id) for r in rows))
        for row in rows:
            assert facts[(row.room, row.task_id)] == await _old_facts_of(s, row, NOW), row.task_id
        projects = excluded_projects()
        active = [r for r in (await s.execute(select(RoomTaskRow).where(
            RoomTaskRow.status.in_(ACTIVE_STATUSES)))).scalars().all()
            if not off_board(r.task_id, r.project, r.refs, projects)]
        stalled = [(NOW - last_activity(r), r.room, r.task_id) for r in active
                   if is_stalled(await _old_facts_of(s, r, NOW), NOW)]
        expected = sorted(stalled, key=lambda t: (-t[0], t[1], t[2]))
    assert [(t.idle, t.room, t.task_id) for t in await stalled_tasks(NOW)] == expected


@pytest.mark.parametrize(("kinds", "handed"), [
    (("released", "review"), True), (("review", "heartbeat", "question", "watchdog_action"), True),
    (("review", "progress", "review"), True), (("review", "paused"), True),
    (("review", "qa_submitted"), True), (("review", "qa_passed"), True),
    *(((("review", kind)), False) for kind in ("blocked", "released", "claimed", "progress", "resumed", "unblocked",
                                             "handoff_accept", "qa_rejected", "qa_deployed"))])
async def test_the_last_news_by_id_decides_the_hand_in(sqlite_db, kinds, handed):
    """Время у событий одно и то же или идёт назад: порядок решает только id."""
    async with get_session() as s:
        for room in ("main", "side"):
            s.add(RoomTaskRow(room=room, task_id="T1", created_by="dot", status="blocked"))
        for n, kind in enumerate(kinds):
            s.add(RoomTaskEventRow(room="main", task_id="T1", kind=kind, agent="claude", at=NOW - timedelta(hours=n)))
            await s.flush()
    async with get_session() as s:
        rows = list((await s.execute(select(RoomTaskRow))).scalars().all())
        seen = await attention_map(s, rows, NOW)
        assert seen == await _old_attention_map(s, rows, NOW)
    paused = "paused" in kinds
    assert (seen["main", "T1"].label_ru == IN_REVIEW) is (handed and not paused)
    assert seen["side", "T1"].state == BLOCKED  # та же карточка в другой комнате ничего не сдавала


async def _cards(count: int) -> None:
    async with get_session() as s:
        for n in range(count):
            room = ROOMS[n % len(ROOMS)]
            s.add(RoomTaskRow(room=room, task_id=f"C{n // len(ROOMS)}", created_by="dot",
                              status="blocked", created_at=NOW - timedelta(days=5),
                              updated_at=NOW - timedelta(days=5)))
            for kind, data in (("claimed", {BATCH: "b"}), ("paused", {"by": "owner"}),
                               ("watchdog_action", {"action": "owner_snooze",
                                                    "until": NOW.isoformat()})):
                s.add(RoomTaskEventRow(room=room, task_id=f"C{n // len(ROOMS)}", kind=kind,
                                       data=data, agent="claude"))
            s.add(RoomTaskQuestionRow(room=room, task_id=f"C{n // len(ROOMS)}", question="?",
                                      asked_by="claude", status="open"))


async def _queries(limit: int) -> tuple[int, int]:
    async with get_session() as s:
        rows = list((await s.execute(select(RoomTaskRow).order_by(
            RoomTaskRow.room, RoomTaskRow.task_id).limit(limit))).scalars().all())
        assert len(rows) == limit
        with _counted() as attention_sql:
            await attention_map(s, rows, NOW)
        with _counted() as stall_sql:
            await facts_map(s, rows, NOW)
    return len(attention_sql), len(stall_sql)


async def test_query_count_does_not_grow_with_cards_only_with_parts(sqlite_db, monkeypatch):
    await _cards(60)
    few, many = await _queries(3), await _queries(60)
    assert few == many
    assert few[1] == 2  # вопросы и последние события, на любое число карточек
    monkeypatch.setattr(owner_block_module, "KEYS_PER_QUERY", 10)
    one_part, six_parts = await _queries(10), await _queries(60)
    assert one_part == few
    assert six_parts == (few[0] * 6, few[1] * 6)


async def test_stalled_tasks_reads_the_same_few_queries_for_any_board(sqlite_db):
    await _cards(3)
    with _counted() as small:
        await stalled_tasks(NOW)
    async with get_session() as s:
        for n in range(3, 60):
            s.add(RoomTaskRow(room="main", task_id=f"X{n}", created_by="dot", status="open",
                              created_at=NOW - timedelta(days=5),
                              updated_at=NOW - timedelta(days=5)))
    with _counted() as big:
        await stalled_tasks(NOW)
    assert len(big) == len(small)
