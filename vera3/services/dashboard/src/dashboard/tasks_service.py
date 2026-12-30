"""Задачи комнаты для пульта: раскладка по attention, той же функцией, что у MCP."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from sqlalchemy import Row
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors.broker_close import close_run_by_owner
from vera_shared.office.executors.broker_marks import open_mark, unfinished
from vera_shared.redact_view import redact_view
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
from vera_shared.room.owner_block import Key, LastEvent
from vera_shared.room.question_view import load_questions
from vera_shared.room.task_attention import attention_map
from vera_shared.timeutil import utc_naive_now

from dashboard import tasks_repo
from dashboard.console import live_repo
from dashboard.console.inbox.problem_details import active_reasons
from dashboard.console.task_links import Link, links
from dashboard.office_voice_delivery import (
    CHECK,
    SENDING,
    VOICE_STATUS_TEXT,
    load_voice_delivery,
)
from dashboard.shared_read import SharedRead
from dashboard.tasks_questions_view import Questions

TABS = ("work", "me", "done")
#: «Нужен я» — только то, что двигает сам владелец: открытый вопрос к нему.
#: Восстановление без вопроса, истёкшая аренда и застой — забота исполнителя и сторожа,
#: они остаются в «В работе» со своей подписью.
ME_STATES = (NEEDS_OWNER,)
DELIVERY_CHECK_WINDOW = timedelta(hours=24)
_FAR_PAST = datetime(1970, 1, 1)


@dataclass(frozen=True)
class TaskItem:
    row: RoomTaskRow
    attention: Attention
    voice_delivery: str | None = None
    attention_reason: str | None = None
    broker_run: str | None = None  # незакрытый прогон брокера: владелец может закрыть его сам
    broker_run_unfinished: bool = False  # конца этого прогона Офис не видел
    revision_links: list[Link] | None = None  # None: последнее событие ОТК ещё не читали


def _delivery_pending(phase: str | None, now: datetime | None, closed_at: datetime | None) -> bool:
    return (phase in (SENDING, CHECK) and now is not None and closed_at is not None
            and now - closed_at <= DELIVERY_CHECK_WINDOW)


def _task_item(row: RoomTaskRow, att: Attention, delivery: str | None,
               now: datetime | None = None, closed_at: datetime | None = None,
               reason: str | None = None, revision_links: list[Link] | None = None) -> TaskItem:
    """Идущая или неподтверждённая доставка результата — признак в «В работе», а не дело
    владельца (12.12.2026 так в «Нужен я» висели три done). Через `DELIVERY_CHECK_WINDOW`
    после закрытия (`closed_at` — событие `done` журнала, оно не переписывается) задача
    уходит в «Готовые» с той же подписью: подтвердить старую отправку уже нечем, а
    повторять её нельзя. Без известного времени закрытия окно считается истёкшим."""
    if delivery not in (SENDING, CHECK):
        if att.dependency_blocked:
            # Это вычисленная помеха очереди, а не событие ручной блокировки.
            written = redact_view(row.waiting_reason) if row.waiting_reason else ""
            reason = att.label_ru + (f". {written}" if written else "")
        return TaskItem(row, att, delivery, reason, revision_links=revision_links)
    fresh = _delivery_pending(delivery, now, closed_at)
    att = replace(att, label_ru=VOICE_STATUS_TEXT[delivery],
                  state=WAITING if fresh else att.state)
    return TaskItem(row, att, delivery, revision_links=revision_links)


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


async def load_tabs(now: datetime | None = None, *, archive_filter=True) -> dict[str, list[TaskItem]]:
    now = now or utc_naive_now()
    async with get_session() as s:
        rows = await tasks_repo.all_tasks(s, archive_filter=archive_filter)
        return split_tabs(await _items(s, rows, now))


async def _items(s: AsyncSession, rows: list[RoomTaskRow], now: datetime) -> list[TaskItem]:
    # Terminal attention depends only on the row. Still check voice delivery for every row.
    active = [row for row in rows if row.status not in (DONE, CANCELLED)]
    latest_qa: dict[Key, LastEvent | None] = {}
    amap = await attention_map(s, active, now, for_display=True, latest_qa=latest_qa)
    amap.update({(r.room, r.task_id): attention(r, now) for r in rows if r.status in (DONE, CANCELLED)})
    delivery = await load_voice_delivery(s, rows, now)
    closed = await tasks_repo.closed_times(s, list(delivery))
    reasons = await active_reasons(s, amap)
    return [_task_item(r, amap[key], delivery.get(key), now, closed.get(key), reasons.get(key),
                       revision_links=links(r, latest_qa[key]) if key in latest_qa else None)
            for r in rows for key in [(r.room, r.task_id)]]


async def _board_items(s: AsyncSession, now: datetime, predicate=True) -> list[TaskItem]:
    return await _items(s, await tasks_repo.board_rows(s, now - DELIVERY_CHECK_WINDOW, predicate=predicate), now)


_board = SharedRead[list[TaskItem]](ttl=2.5)


async def _shared_board(now: datetime, revision: int | None = None) -> list[TaskItem]:
    """The board for readers of one journal revision: polls that overlap share one computation."""
    async def build() -> list[TaskItem]:
        async with get_session() as s:
            return await _board_items(s, now)
    if revision is None:
        async with get_session() as s:
            revision = await live_repo.last_event_id(s)
    return await _board.get((revision, int(now.timestamp() / 2.5)), build)


async def load_board(now: datetime, revision: int | None = None) -> tuple[dict[str, list[TaskItem]], int]:
    """revision: the journal cursor the caller has just read, so that it is not read twice."""
    items = await _shared_board(now, revision)
    async with get_session() as s:
        return split_tabs(items), await _completed_count(s, items)


async def load_open(now: datetime, *, fresh: bool = False) -> list[TaskItem]:
    """Незакрытые карточки и завершённые, чей результат ещё доставляется. Архив не читается."""
    if fresh:
        async with get_session() as s:
            items = await _board_items(s, now)
    else:
        items = await _shared_board(now)
    tabs = split_tabs(items)
    return [*tabs["me"], *tabs["work"]]


async def load_queue(now: datetime, *, predicate=True) -> tuple[dict[str, list[TaskItem]], int]:
    """Вкладки, где в done только закрытое за сутки, и размер архива из последних CLOSED_LIMIT закрытий."""
    async with get_session() as s:
        items = await _board_items(s, now, predicate)
        return split_tabs(items), await tasks_repo.count_archive(s, skip=_delivering(items), predicate=predicate)


async def load_archive(now: datetime, since: datetime, limit: int, *, predicate=True) -> list[TaskItem]:
    if limit <= 0:
        return []
    async with get_session() as s:
        rows = await tasks_repo.archive_rows(s, now, since, limit, predicate=predicate)
        items = await _done_items(s, rows, now)
        return [item for item in items if classify(item.attention) == "done"]


async def task_exists(room: str, task_id: str) -> bool:
    async with get_session() as s:
        return await tasks_repo.task_exists(s, room, task_id)


def _delivering(items: list[TaskItem]) -> list[tuple[str, str]]:
    return [(item.row.room, item.row.task_id) for item in items
            if item.row.status == DONE and classify(item.attention) != "done"]


async def completed_count(items: list[TaskItem]) -> int:
    async with get_session() as s:
        return await _completed_count(s, items)


async def _completed_count(s: AsyncSession, items: list[TaskItem]) -> int:
    return max(0, await tasks_repo.count_completed(s) - len(_delivering(items)))


async def load_items(keys: list[tuple[str, str]], now: datetime) -> list[TaskItem]:
    """Только названные задачи — для дельты живых обновлений; пропавшие строки не возвращает."""
    async with get_session() as s:
        rows = await tasks_repo.tasks_by_keys(s, keys)
        return await _items(s, rows, now)


async def load_recent_done(now: datetime, since: datetime) -> list[TaskItem]:
    async with get_session() as s:
        rows = await tasks_repo.recent_done_rows(s, since)
        return await _done_items(s, rows, now)


async def pending_deliveries(s: AsyncSession, rows: Sequence[RoomTaskRow | Row], now: datetime) -> dict[Key, str]:
    """Закрытые задачи, которые из-за доставки ещё показываются в работе."""
    delivery = await load_voice_delivery(s, rows, now)
    closed = await tasks_repo.closed_times(s, list(delivery))
    return {key: phase for key, phase in delivery.items() if _delivery_pending(phase, now, closed.get(key))}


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
        latest_qa: dict[Key, LastEvent | None] = {}
        amap = await attention_map(s, [row], now, for_display=True, latest_qa=latest_qa)
        events = await tasks_repo.task_events(s, room, task_id, recent_story=recent_story)
        qs = await load_questions(s, room, task_id)
        delivery = await load_voice_delivery(s, [row], now)
        closed = await tasks_repo.closed_times(s, list(delivery))
        reasons = await active_reasons(s, amap)
        mark = await open_mark(s, room, task_id)
    key = (row.room, row.task_id)
    item = _task_item(row, amap[key], delivery.get(key), now, closed.get(key), reasons.get(key),
                      revision_links=links(row, latest_qa[key]))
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


async def owner_pause(room: str, task_id: str, reason: str, *, paused: bool) -> dict:
    act = owner_actions.pause_by_owner if paused else owner_actions.resume_by_owner
    return await act(room=room, task_id=task_id, reason=reason)


async def owner_move(room: str, task_id: str, reason: str, *, action: str,
                     request_id: str | None = None) -> dict:
    """Кнопки владельца, которые двигают задачу: continue / snooze / cancel."""
    if action == "snooze":
        return await owner_task_actions.snooze_by_owner(room=room, task_id=task_id, reason=reason,
                                                        request_id=request_id)
    acts = {"continue": owner_task_actions.continue_by_owner,
            "cancel": owner_task_actions.cancel_by_owner}
    if action not in acts:
        raise ValueError(f"unknown owner action {action!r}")
    return await acts[action](room=room, task_id=task_id, reason=reason)


async def owner_resolve_wait(room: str, task_id: str, reason: str) -> dict:
    return await owner_actions.resolve_wait_by_owner(room=room, task_id=task_id, reason=reason)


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
