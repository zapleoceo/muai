"""Вкладки `/tasks`: раскладка задач по attention, той же функцией, что у MCP."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors.broker_close import close_run_by_owner
from vera_shared.office.executors.broker_marks import open_mark, unfinished
from vera_shared.room import owner_actions, owner_task_actions, questions, recovery
from vera_shared.room.attention import (
    CANCELLED,
    DONE,
    NEEDS_OWNER,
    WAITING,
    Attention,
    attention,
)
from vera_shared.room.intervals import Segment, build_segments
from vera_shared.room.question_view import load_questions
from vera_shared.room.task_attention import attention_map
from vera_shared.timeutil import utc_naive_now

from dashboard import tasks_repo
from dashboard.console.inbox.problem_details import active_reasons
from dashboard.office_voice_delivery import (
    CHECK,
    SENDING,
    VOICE_STATUS_TEXT,
    load_voice_delivery,
)
from dashboard.tasks_gantt import GanttRow
from dashboard.tasks_questions_view import Questions

TABS = ("work", "me", "done")
#: «Нужен я» — только то, что двигает сам владелец: открытый вопрос к нему.
#: Восстановление без вопроса, истёкшая аренда и застой — забота исполнителя и сторожа,
#: они остаются в «В работе» со своей подписью.
ME_STATES = (NEEDS_OWNER,)
DELIVERY_CHECK_WINDOW = timedelta(hours=24)
_FAR_PAST = datetime(1970, 1, 1)
# Личный блок /tasks; всё остальное — «Рабочие проекты». Сравнение без учёта регистра.
PERSONAL_PROJECTS = frozenset({"личное", "личные проекты", "личные интеграции", "устройства",
                               "vera", "sniffer"})
NO_PROJECT = "Без проекта"
WORK_BLOCK = "Рабочие проекты"
PERSONAL_BLOCK = "Личное и Vera"


@dataclass(frozen=True)
class TaskItem:
    row: RoomTaskRow
    attention: Attention
    voice_delivery: str | None = None
    attention_reason: str | None = None
    broker_run: str | None = None  # незакрытый прогон брокера: владелец может закрыть его сам
    broker_run_unfinished: bool = False  # конца этого прогона Офис не видел


def _task_item(row: RoomTaskRow, att: Attention, delivery: str | None,
               now: datetime | None = None, closed_at: datetime | None = None,
               reason: str | None = None) -> TaskItem:
    """Идущая или неподтверждённая доставка результата — признак в «В работе», а не дело
    владельца (12.12.2026 так в «Нужен я» висели три done). Через `DELIVERY_CHECK_WINDOW`
    после закрытия (`closed_at` — событие `done` журнала, оно не переписывается) задача
    уходит в «Готовые» с той же подписью: подтвердить старую отправку уже нечем, а
    повторять её нельзя. Без известного времени закрытия окно считается истёкшим."""
    if delivery not in (SENDING, CHECK):
        return TaskItem(row, att, delivery, reason)
    fresh = (now is not None and closed_at is not None
             and now - closed_at <= DELIVERY_CHECK_WINDOW)
    att = replace(att, label_ru=VOICE_STATUS_TEXT[delivery],
                  state=WAITING if fresh else att.state)
    return TaskItem(row, att, delivery)


def classify(att: Attention) -> str:
    if att.state in (DONE, CANCELLED):
        return "done"
    return "me" if att.state in ME_STATES else "work"


def _sort_key(item: TaskItem) -> tuple[int, float]:
    last = item.row.last_progress_at or item.row.updated_at or _FAR_PAST
    return (item.row.priority, -last.timestamp())


def split_tabs(items: list[TaskItem]) -> dict[str, list[TaskItem]]:
    tabs: dict[str, list[TaskItem]] = {t: [] for t in TABS}
    for it in items:
        tabs[classify(it.attention)].append(it)
    for lst in tabs.values():
        lst.sort(key=_sort_key)
    return tabs


@dataclass(frozen=True)
class Group:
    name: str
    items: list[TaskItem]
    attention: int


@dataclass(frozen=True)
class Block:
    title: str
    groups: list[Group]

    @property
    def count(self) -> int:
        return sum(len(g.items) for g in self.groups)


def project_name(item: TaskItem) -> str:
    return (item.row.project or "").strip() or NO_PROJECT


def group_tasks(items: list[TaskItem]) -> list[Block]:
    """Два блока, в них группы по проекту: больше задач «нужен я», затем имя; внутри — порядок входа."""
    by_key: dict[str, list[TaskItem]] = {}
    names: dict[str, str] = {}
    for it in items:
        name = project_name(it)
        by_key.setdefault(name.casefold(), []).append(it)
        names.setdefault(name.casefold(), name)
    work: list[Group] = []
    personal: list[Group] = []
    for key, lst in by_key.items():
        g = Group(names[key], lst, sum(1 for i in lst if i.attention.state in ME_STATES))
        (personal if key in PERSONAL_PROJECTS else work).append(g)
    nokey = NO_PROJECT.casefold()
    work.sort(key=lambda g: (g.name.casefold() == nokey, -g.attention, g.name.casefold()))
    personal.sort(key=lambda g: (-g.attention, g.name.casefold()))
    return [b for b in (Block(WORK_BLOCK, work), Block(PERSONAL_BLOCK, personal)) if b.groups]


async def load_tabs(now: datetime | None = None, *, archive_filter=True) -> dict[str, list[TaskItem]]:
    now = now or utc_naive_now()
    async with get_session() as s:
        rows = await tasks_repo.all_tasks(s, archive_filter=archive_filter)
        return split_tabs(await _items(s, rows, now))


async def _items(s: AsyncSession, rows: list[RoomTaskRow], now: datetime) -> list[TaskItem]:
    # Terminal attention depends only on the row. Still check voice delivery for every row.
    active = [row for row in rows if row.status not in (DONE, CANCELLED)]
    amap = await attention_map(s, active, now)
    amap.update({(r.room, r.task_id): attention(r, now) for r in rows if r.status in (DONE, CANCELLED)})
    delivery = await load_voice_delivery(s, rows, now)
    closed = await tasks_repo.closed_times(s, list(delivery))
    reasons = await active_reasons(s, amap)
    return [_task_item(r, amap[key], delivery.get(key), now, closed.get(key), reasons.get(key))
            for r in rows for key in [(r.room, r.task_id)]]


async def load_board(now: datetime) -> tuple[dict[str, list[TaskItem]], int]:
    async with get_session() as s:
        rows = await tasks_repo.board_rows(s, now - DELIVERY_CHECK_WINDOW)
        items = await _items(s, rows, now)
        return split_tabs(items), await _completed_count(s, items)


async def completed_count(items: list[TaskItem]) -> int:
    async with get_session() as s:
        return await _completed_count(s, items)


async def _completed_count(s: AsyncSession, items: list[TaskItem]) -> int:
    delivering = sum(item.row.status == DONE and classify(item.attention) != "done" for item in items)
    return max(0, await tasks_repo.count_completed(s) - delivering)


async def load_items(keys: list[tuple[str, str]], now: datetime) -> list[TaskItem]:
    """Только названные задачи — для дельты живых обновлений; пропавшие строки не возвращает."""
    async with get_session() as s:
        rows = await tasks_repo.tasks_by_keys(s, keys)
        return await _items(s, rows, now)


async def load_recent_done(now: datetime, since: datetime) -> list[TaskItem]:
    async with get_session() as s:
        rows = await tasks_repo.recent_done_rows(s, since)
        return await _done_items(s, rows, now)


async def filtered_completed_count(now: datetime, predicate) -> int:
    async with get_session() as s:
        total = await tasks_repo.count_completed(s, predicate=predicate)
        recent = await tasks_repo.recent_done_rows(s, now - DELIVERY_CHECK_WINDOW, predicate=predicate)
        items = await _done_items(s, recent, now)
        return max(0, total - sum(classify(item.attention) != "done" for item in items))


async def load_completed_page(now: datetime, before: tuple[datetime, str, str] | None,
                              limit: int, *, predicate=True) -> tuple[list[TaskItem], RoomTaskRow | None]:
    async with get_session() as s:
        rows = await tasks_repo.completed_rows(s, before, limit + 1, predicate=predicate)
        tail = rows[limit - 1] if len(rows) > limit else None
        items = await _done_items(s, rows[:limit], now)
    return [item for item in items if classify(item.attention) == "done"], tail


async def _done_items(s: AsyncSession, rows: list[RoomTaskRow], now: datetime) -> list[TaskItem]:
    delivery = await load_voice_delivery(s, rows, now)
    closed = await tasks_repo.closed_times(s, list(delivery))
    return [_task_item(r, attention(r, now), delivery.get(key), now, closed.get(key))
            for r in rows for key in [(r.room, r.task_id)]]


async def load_detail(room: str, task_id: str, now: datetime | None = None, *,
                      recent_story: bool = False,
                      ) -> tuple[TaskItem, list[RoomTaskEventRow], Questions] | None:
    now = now or utc_naive_now()
    async with get_session() as s:
        row = await tasks_repo.one_task(s, room, task_id)
        if row is None:
            return None
        amap = await attention_map(s, [row], now)
        events = await tasks_repo.task_events(s, room, task_id, recent_story=recent_story)
        qs = await load_questions(s, room, task_id)
        delivery = await load_voice_delivery(s, [row], now)
        closed = await tasks_repo.closed_times(s, list(delivery))
        reasons = await active_reasons(s, amap)
        mark = await open_mark(s, room, task_id)
    key = (row.room, row.task_id)
    item = _task_item(row, amap[key], delivery.get(key), now, closed.get(key), reasons.get(key))
    return replace(item, broker_run=_run_label(mark),
                   broker_run_unfinished=mark is not None and unfinished(mark)), events, qs


def _run_label(mark: RoomTaskEventRow | None) -> str | None:
    if mark is None or mark.data is None:
        return None
    run = mark.data["broker_run"]
    return f"прогон {run['run_id']}" if run.get("run_id") else f"прогон с ключом {run['key']}"


async def submit_answer(room: str, task_id: str, qid: int, text: str,
                        *, require_open: bool = False) -> None:
    if require_open:
        await questions.answer(room=room, task_id=task_id, qid=qid, text=text, require_open=True)
    else:
        await questions.answer(room=room, task_id=task_id, qid=qid, text=text)


async def owner_pause(room: str, task_id: str, reason: str, *, paused: bool) -> None:
    act = owner_actions.pause_by_owner if paused else owner_actions.resume_by_owner
    await act(room=room, task_id=task_id, reason=reason)


async def owner_move(room: str, task_id: str, reason: str, *, action: str) -> None:
    """Кнопки владельца, которые двигают задачу: continue / snooze / cancel."""
    acts = {"continue": owner_task_actions.continue_by_owner,
            "snooze": owner_task_actions.snooze_by_owner,
            "cancel": owner_task_actions.cancel_by_owner}
    if action not in acts:
        raise ValueError(f"unknown owner action {action!r}")
    await acts[action](room=room, task_id=task_id, reason=reason)


async def owner_resolve_wait(room: str, task_id: str, reason: str) -> None:
    await owner_actions.resolve_wait_by_owner(room=room, task_id=task_id, reason=reason)


async def owner_close_question(room: str, task_id: str, qid: int, reason: str,
                               expected_fencing_token: int) -> None:
    await owner_actions.close_question_by_owner(
        room=room, task_id=task_id, qid=qid, reason=reason,
        expected_fencing_token=expected_fencing_token)


async def owner_close_broker_run(room: str, task_id: str, reason: str,
                                 expected_fencing_token: int, *, run_ended: bool = False) -> None:
    await close_run_by_owner(room=room, task_id=task_id, reason=reason,
                             expected_fencing_token=expected_fencing_token, run_ended=run_ended)


async def owner_recover(room: str, task_id: str, expected_fencing_token: int, *,
                        stop_source: str, effects: str, residual_risk_ack: bool,
                        run_ref: str | None, stop_ref: str | None) -> None:
    await recovery.recover(room=room, task_id=task_id,
                           expected_fencing_token=expected_fencing_token,
                           stop_source=stop_source, effects=effects,
                           residual_risk_ack=residual_risk_ack, run_ref=run_ref,
                           stop_ref=stop_ref)


async def owner_start(room: str, task_id: str, expected_fencing_token: int, *, status: str,
                      clear_wait: bool, auto_pickup: str, reason: str | None) -> None:
    await recovery.start(room=room, task_id=task_id,
                         expected_fencing_token=expected_fencing_token,
                         status=status, clear_wait=clear_wait,  # type: ignore[arg-type]
                         auto_pickup=auto_pickup, reason=reason)  # type: ignore[arg-type]


def plan_of(row: RoomTaskRow) -> tuple[datetime, datetime] | None:
    if row.plan_start and row.plan_end and row.plan_end > row.plan_start:
        return (row.plan_start, row.plan_end)
    return None


def segments_of(row: RoomTaskRow, events: list[RoomTaskEventRow], now: datetime) -> list[Segment]:
    return build_segments(events, now=now, lease_until=row.lease_until)


async def load_gantt_rows(items: list[TaskItem], now: datetime) -> list[GanttRow]:
    async with get_session() as s:
        events = await tasks_repo.events_of_tasks(
            s, [(i.row.room, i.row.task_id) for i in items])
    by_task: dict[tuple[str, str], list[RoomTaskEventRow]] = {}
    for e in events:
        by_task.setdefault((e.room, e.task_id), []).append(e)
    ordered = [(g.name, i) for b in group_tasks(items) for g in b.groups for i in g.items]
    return [GanttRow(i.row.title or i.row.task_id,
                     segments_of(i.row, by_task.get((i.row.room, i.row.task_id), []), now),
                     plan_of(i.row), name) for name, i in ordered]
