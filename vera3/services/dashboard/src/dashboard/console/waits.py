"""Кого или чего ждёт карточка доски: владельца, агента, срока или другой карточки. Только чтение.

Правила и порядок описаны в docs/agents-now.md. Число запросов постоянно и не зависит от числа карточек.
Этап карточек, выданных вместе с другими, считает `office.batch_stages`, здесь он только переводится в ответ.
"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import Row, and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox.runtime_rapid.owner_names import OWNER_NAMES as OWNER_NAMES
from vera_shared.office.batch_claims import BATCH, HIDDEN
from vera_shared.office.batch_stages import Stage, batch_now, batch_stages
from vera_shared.pult_bridge import ACTOR, SEAT
from vera_shared.redact_view import redact_view
from vera_shared.room.attention import (
    ANSWERED,
    CANCELLED,
    DONE,
    JIRA,
    NEEDS_OWNER,
    RECOVERY_HOLD,
)
from vera_shared.room.owner_block import key_parts
from vera_shared.room.personal import is_personal, private_recipient
from vera_shared.room.privacy import may_name
from vera_shared.room.qa import KINDS as QA_KINDS
from vera_shared.room.review_guard import verification_after
from vera_shared.room.wait_link import awaited_cards

from dashboard.console.areas import AreaRules, area_of
from dashboard.console.contracts import BatchStage, ReviewPlace, WaitsFor
from dashboard.tasks_service import TaskItem

FINAL = (DONE, CANCELLED)
QUESTION_WINDOW = timedelta(days=7)
QUESTION_LIMIT = 500
_HELD, _WAITING, _OFFER = ("claimed", "handoff_accept"), "waiting", "handoff_offer"

_REVIEW: dict[str, ReviewPlace] = {"qa_submitted": "check", "qa_running": "check", "qa_fallback": "check",
                                  "qa_passed": "passed", "qa_deployed": "passed"}

Key = tuple[str, str]
Marks = dict[tuple[str, str, str], datetime]
Dependency = tuple[RoomTaskRow, int | None]


@dataclass(frozen=True)
class Waits:
    """Ответ для набора карточек; нет ключа — ожидания (или живого держателя) нет."""
    waits_for: dict[Key, WaitsFor] = field(default_factory=dict)
    held_since: dict[Key, datetime] = field(default_factory=dict)
    batch: dict[Key, BatchStage] = field(default_factory=dict)
    review: dict[Key, ReviewPlace] = field(default_factory=dict)
    batch_id: dict[Key, str] = field(default_factory=dict)
    depends_on: dict[Key, list[str]] = field(default_factory=dict)


def asks_owner(item: TaskItem) -> bool:
    """Ждёт ответа владельца на вопрос, а не проверки доставки голосового результата."""
    row = item.row
    # Older clients recorded a decision request as wait(owner). It has a dedicated
    # wait_resolve action and must not trigger a second Telegram message.
    legacy = (row.status not in FINAL and row.waiting_decision_owner == "owner"
              and row.waiting_until is not None and bool(row.waiting_reason) and item.attention.question_with != JIRA)
    return (item.attention.state == NEEDS_OWNER or legacy) and item.voice_delivery is None


def _key(row: RoomTaskRow) -> Key:
    return row.room, row.task_id


def _live(row: RoomTaskRow, now: datetime) -> bool:
    return bool(row.lease_holder and row.lease_until is not None and row.lease_until > now)


def _name(value: str | None) -> str | None:
    """Имя с похожей на секрет частью не показываем совсем."""
    return value if value and redact_view(value) == value else None


def _is_owner(name: str | None) -> bool:
    return (name or "").strip().casefold() in OWNER_NAMES


async def _marks(s: AsyncSession, keys: set[Key]) -> tuple[Marks, set[Key]]:
    """Время последнего взятия, объявленного ожидания и предложенной передачи.
    Второе значение: карточки, которые хоть раз выдавали вместе с другими."""
    e = RoomTaskEventRow
    offer = and_(e.kind == _OFFER, e.data["action"].as_string() == "offer")
    rows = (await s.execute(
        select(e.room, e.task_id, e.kind, func.max(e.at), func.count(e.data[BATCH].as_string()))
        .where(e.room.in_({r for r, _ in keys}), e.task_id.in_({t for _, t in keys}),
               or_(e.kind.in_((*_HELD, _WAITING)), offer))
        .group_by(e.room, e.task_id, e.kind))).all()
    rows = [row for row in rows if (row[0], row[1]) in keys]
    return ({(room, task_id, kind): at for room, task_id, kind, at, _ in rows},
            {(room, task_id) for room, task_id, _, _, batches in rows if batches})


async def _open_dependencies(s: AsyncSession, rows: list[RoomTaskRow]) -> dict[Key, Dependency]:
    wanted = {(r.room, str(d)) for r in rows for d in r.depends_on or []}
    t, e = RoomTaskRow, RoomTaskEventRow
    number = select(func.min(e.id)).where(e.room == t.room, e.task_id == t.task_id).correlate(t).scalar_subquery()
    found: dict[Key, Dependency] = {}
    for part in key_parts(wanted):
        query = (select(t, number).options(load_only(t.room, t.task_id, t.title, t.status, t.project, t.personal,
                                                    t.refs, t.paths, t.lease_holder, t.holder_session, t.lease_until))
                 .where(tuple_(t.room, t.task_id).in_(part), t.status.notin_(FINAL)))
        found.update({_key(row): (row, public_number) for row, public_number in await s.execute(query)})
    return found


async def _held_batches(s: AsyncSession, keys: set[Key]) -> dict[Key, str]:
    """Пачка нынешней аренды: по ней доска связывает карточки. Без выданных вместе запроса нет."""
    if not keys:
        return {}
    t = RoomTaskRow
    found = await s.execute(select(t.room, t.task_id, batch_now(t)).where(
        t.room.in_({r for r, _ in keys}), t.task_id.in_({k for _, k in keys})))
    return {(room, task_id): batch for room, task_id, batch in found if batch and (room, task_id) in keys}


async def _reviews(s: AsyncSession, rows: list[RoomTaskRow]) -> dict[Key, ReviewPlace]:
    """Место сданной работы по последней записи ОТК. Заключение относится к коду, а не к номеру аренды."""
    held = {_key(row) for row in rows if row.lease_holder}
    if not held:
        return {}
    e = RoomTaskEventRow
    last = (select(func.max(e.id))
            .where(e.room.in_({r for r, _ in held}), e.task_id.in_({t for _, t in held}), e.kind.in_(QA_KINDS))
            .group_by(e.room, e.task_id))
    found = await s.execute(select(e.room, e.task_id, e.kind).where(e.id.in_(last),
                                                                     ~verification_after(e.id, e.room, e.task_id)))
    return {(room, task_id): _REVIEW[kind] for room, task_id, kind in found
            if kind in _REVIEW and (room, task_id) in held}


async def _agent_questions(s: AsyncSession, rows: list[RoomTaskRow],
                           now: datetime) -> dict[Key, tuple[str, datetime]]:
    """Последний вопрос держателя другому агенту по этой карточке, на который тот не ответил."""
    held = {_key(row): row for row in rows if _live(row, now)}
    if not held:
        return {}
    m = RoomMessageRow
    scope = (m.room.in_({r for r, _ in held}), m.task_id.in_({t for _, t in held}))
    asked = (await s.execute(
        select(m.id, m.message_id, m.room, m.task_id, m.from_agent, m.from_session, m.to_agent,
               m.created_at)
        .where(*scope, m.status == "question", m.to_agent.is_not(None),
               m.created_at >= now - QUESTION_WINDOW)
        .order_by(m.id.desc()).limit(QUESTION_LIMIT))).all()
    asked = [q for q in asked if _by_holder(q, held.get((q.room, q.task_id)), now)]
    if not asked:
        return {}
    replies = (await s.execute(
        select(m.id, m.room, m.task_id, m.from_agent, m.in_reply_to)
        .where(m.room.in_({q.room for q in asked}), m.id > min(q.id for q in asked),
               m.from_agent.in_({q.to_agent for q in asked}), m.status != "ack",
               or_(m.in_reply_to.in_({q.message_id for q in asked}),
                   m.task_id.in_({q.task_id for q in asked}))))).all()
    out: dict[Key, tuple[str, datetime]] = {}
    for q in asked:
        answered = any(r.room == q.room and r.from_agent == q.to_agent and r.id > q.id
                       and (r.in_reply_to == q.message_id or r.task_id == q.task_id) for r in replies)
        if not answered:
            out.setdefault((q.room, q.task_id), (q.to_agent, q.created_at))
    return out


def _by_holder(question, row: RoomTaskRow | None, now: datetime) -> bool:
    """Вопрос нынешнего держателя другому агенту, после которого он не пошёл дальше."""
    if (row is None or question.from_agent != row.lease_holder or not question.to_agent
            or question.to_agent == question.from_agent or _is_owner(question.to_agent)):
        return False
    if question.from_session and row.holder_session and question.from_session != row.holder_session:
        return False
    waits = row.waiting_until is not None and row.waiting_until > now
    return waits or row.last_progress_at is None or row.last_progress_at <= question.created_at


def reads_personal() -> bool:
    """Агент читает Пульт под своим именем, без имени это сам владелец."""
    actor, seat = ACTOR.get(), SEAT.get() or {}
    return actor is None or private_recipient(actor, seat.get("session"))


def reader_may_name(card: RoomTaskRow | Row) -> bool:
    """Правило `room.privacy` для того, кто сейчас читает Пульт."""
    return may_name(card) and (reads_personal() or not is_personal(card))


def may_show(row: RoomTaskRow, other: RoomTaskRow, rules: AreaRules) -> bool:
    return bool(area_of(other, rules) == area_of(row, rules) and _name(other.task_id) and reader_may_name(other))


def _named(row: RoomTaskRow, found: dict[Key, Dependency], rules: AreaRules) -> list[str]:
    """Незаконченные зависимости, которые можно назвать читателю."""
    return [str(d) for d in row.depends_on or [] if str(d) != row.task_id
            and (other := found.get((row.room, str(d)))) and may_show(row, other[0], rules)]


def _dependency(row: RoomTaskRow, keys: Collection[str], found: dict[Key, Dependency], rules: AreaRules,
                now: datetime, since: datetime | None = None) -> WaitsFor | None:
    """Карточку другой области, с номером-секретом или невидимую читателю не называем: только факт ожидания."""
    cards = [found[(row.room, str(d))] for d in keys
             if str(d) != row.task_id and (row.room, str(d)) in found]
    if not cards:
        return None
    named = next(((c, number) for c, number in cards if number is not None and may_show(row, c, rules)), None)
    if named is None:
        return WaitsFor(kind="task", since=since)
    shown, number = named
    live = _live(shown, now)
    return WaitsFor(kind="task", task_id=shown.task_id, task_room=shown.room, task_number=number,
                    task_title=redact_view(shown.title or "") or None, task_status=shown.status, since=since,
                    agent=_name(shown.lease_holder) if live else None,
                    session=_name(shown.holder_session) if live else None)


def _wait(item: TaskItem, now: datetime, rules: AreaRules, marks: Marks,
          questions: dict[Key, tuple[str, datetime]],
          found: dict[Key, Dependency]) -> WaitsFor | None:
    """Первая подходящая причина: владелец, агент, срок, карточка."""
    row, att = item.row, item.attention
    declared = marks.get((*_key(row), _WAITING))
    if asks_owner(item):
        return WaitsFor(kind="owner", since=att.since if att.state == NEEDS_OWNER else declared)
    if att.question_with:
        return WaitsFor(kind="agent", agent=att.question_with, since=att.since)
    if att.owner_paused:
        return WaitsFor(kind="time" if att.snoozed_until else "owner")
    if _is_owner(row.waiting_decision_owner):
        return WaitsFor(kind="owner", since=declared)
    if att.state == RECOVERY_HOLD:
        return WaitsFor(kind="owner", since=att.since)
    if att.state == ANSWERED:
        return None  # ответ уже есть, ход за исполнителем
    if row.pending_handoff_to and _live(row, now):
        return WaitsFor(kind="agent", agent=_name(row.pending_handoff_to),
                        since=marks.get((*_key(row), _OFFER)))
    if _key(row) in questions:
        agent, since = questions[_key(row)]
        return WaitsFor(kind="agent", agent=_name(agent), since=since)
    if row.waiting_decision_owner:
        # A coordinator checks an external condition; naming one is not an unanswered Room question.
        return (_dependency(row, sorted(awaited_cards(row)), found, rules, now, declared)
                or WaitsFor(kind="external", agent=_name(row.waiting_decision_owner), since=declared))
    if row.waiting_until is not None and row.waiting_until > now:
        return (_dependency(row, sorted(awaited_cards(row)), found, rules, now, declared)
                or WaitsFor(kind="time", since=declared))
    return _dependency(row, row.depends_on or [], found, rules, now)


def _batch(stage: Stage) -> BatchStage:
    named = [name for key in stage.after if key != HIDDEN and (name := _name(key))]
    return BatchStage(stage=stage.name, since=stage.since, reported=stage.reported, after=named,
                      after_hidden=len(named) < len(stage.after), overdue=stage.overdue)


async def _stages(s: AsyncSession, keys: set[Key], now: datetime) -> dict[Key, BatchStage]:
    return {key: _batch(stage) for key, stage in (await batch_stages(s, keys, now)).items()} if keys else {}


async def item_stages(items: list[TaskItem], now: datetime) -> dict[Key, BatchStage]:
    """Этапы карточек из общего списка. Ни одной выданной вместе с другими нет — нет и запроса."""
    keys = set()
    stages = {}
    for item in items:
        if not item.attention.batched or item.row.status in FINAL:
            continue
        key = _key(item.row)
        if stage := item.attention.batch_stage:
            stages[key] = _batch(stage)
        else:
            keys.add(key)
    if not keys:
        return stages
    async with get_session() as s:
        stages.update(await _stages(s, keys, now))
    return stages


async def card_batch(row: RoomTaskRow, events: list[RoomTaskEventRow], now: datetime) -> Waits | None:
    """Этап одной открытой карточки. Журнал уже прочитан: без отметки в нём запросов нет."""
    if row.status in FINAL or not any((event.data or {}).get(BATCH) for event in events):
        return None
    async with get_session() as s:
        return Waits(batch=await _stages(s, {_key(row)}, now))


async def card_wait(item: TaskItem, now: datetime, rules: AreaRules) -> WaitsFor | None:
    """Чего ждёт одна открытая карточка. Журнал и зависимости читаются, только когда ожидание объявлено."""
    row = item.row
    if row.status in FINAL:
        return None
    async with get_session() as s:
        dated = row.waiting_until or row.waiting_decision_owner or row.pending_handoff_to
        marks = (await _marks(s, {_key(row)}))[0] if dated else {}
        return _wait(item, now, rules, marks, await _agent_questions(s, [row], now), await _open_dependencies(s, [row]))


async def board_waits(items: list[TaskItem], now: datetime, rules: AreaRules) -> Waits:
    """Ожидания и время взятия для открытых карточек: не больше пяти запросов на весь набор,
    ещё три, если среди карточек есть выданные вместе с другими."""
    opened = [item for item in items if item.row.status not in FINAL]
    if not opened:
        return Waits()
    rows = [item.row for item in opened]
    async with get_session() as s:
        marks, batched = await _marks(s, {_key(row) for row in rows})
        found = await _open_dependencies(s, rows)
        questions = await _agent_questions(s, rows, now)
        review = await _reviews(s, rows)
        batch = {_key(item.row): _batch(item.attention.batch_stage) for item in opened if item.attention.batch_stage}
        batch.update(await _stages(s, batched - batch.keys(), now))
        batch_id = await _held_batches(s, batched)
    depends_on = {_key(row): names for row in rows if (names := _named(row, found, rules))}
    waits: dict[Key, WaitsFor] = {}
    held: dict[Key, datetime] = {}
    for item in opened:
        key = _key(item.row)
        wait = _wait(item, now, rules, marks, questions, found)
        if wait is not None:
            waits[key] = wait
        taken = [at for kind in _HELD if (at := marks.get((*key, kind))) is not None]
        if taken and _live(item.row, now):
            held[key] = max(taken)
    return Waits(waits, held, batch, review, batch_id, depends_on)
