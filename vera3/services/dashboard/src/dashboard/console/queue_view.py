"""Очередь и карточка: сериализация того, что уже считают сервисы `/tasks`."""
from __future__ import annotations

import base64
import binascii
import json
from asyncio import gather
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Row
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.full_brief import whole_step
from vera_shared.office.janitor.notes import janitor_notes
from vera_shared.office.pm_engine import stand_in
from vera_shared.redact_view import redact_tree, redact_view
from vera_shared.room.attention import (
    BLOCKED,
    CANCELLED,
    DONE,
    LEASE_EXPIRED,
    PAUSED,
    STALE_PROGRESS,
    UNASSIGNED,
    WAITING,
)
from vera_shared.room.comments import load_comments
from vera_shared.room.executor_capacity import quota_only
from vera_shared.room.owner_block import BY_OWNER, pause_state
from vera_shared.room.personal import is_personal
from vera_shared.room.task_number import task_number
from vera_shared.timeutil import utc_naive_now

from dashboard import tasks_repo
from dashboard.console import live_repo, pm_handoff, task_effort, task_estimate
from dashboard.console.areas import Area, AreaRules, area_of, load_rules
from dashboard.console.card_links import linked_cards
from dashboard.console.contracts import (
    AnswerView,
    CardStep,
    CommentView,
    CompletedQueue,
    EventView,
    Holder,
    JanitorNote,
    PublicRouteCard,
    QuestionView,
    QueueItem,
    QueueView,
    TaskCard,
    WaitsFor,
)
from dashboard.console.executor_passports import with_passports
from dashboard.console.project_filter import display_scope
from dashboard.console.queue_filter import queue_filter
from dashboard.console.registrations import registration_reference
from dashboard.console.waits import (
    Waits,
    asks_owner,
    board_waits,
    card_batch,
    card_wait,
)
from dashboard.tasks_questions_view import Questions
from dashboard.tasks_service import (
    TABS,
    TaskItem,
    filtered_completed_count,
    load_archive,
    load_board,
    load_completed_page,
    load_detail,
    load_queue,
)

DONE_LIMIT = 100
COMPLETED_PAGE_SIZE = 25
# «закрыто за сутки» на сводке: то же окно, что у клиента (state done, state_since за 24 ч)
DONE_DAY = timedelta(hours=24)


def _text(value: str | None) -> str | None:
    return redact_view(value) if value else None


def _age(since: datetime | None, now: datetime) -> int | None:
    return None if since is None else max(int((now - since).total_seconds()), 0)


def queue_item(item: TaskItem, now: datetime, rules: AreaRules | None = None,
               janitor: dict[str, Any] | None = None, waits: Waits | None = None) -> QueueItem:
    row = item.row
    live = row.lease_holder and row.lease_until is not None and row.lease_until > now
    holder = Holder(agent=row.lease_holder, session=row.holder_session,
                    account=row.holder_account, lease_until=row.lease_until,
                    reference=registration_reference(row.holder_instance, row.holder_epoch)
                    if row.holder_instance and row.holder_epoch else None) if live else None
    state, label, since = item.attention.state, item.attention.label_ru, item.attention.since
    asks = asks_owner(item)
    if (state == BLOCKED and not item.attention.dependency_blocked and not asks and not item.attention.owner_paused
            and row.waiting_decision_owner is None and row.waiting_until and row.waiting_until > now):
        state, label, since = WAITING, "ждёт до срока", row.waiting_until
    if item.attention.question_blocked and not item.attention.owner_paused:
        state = BLOCKED
    until = row.waiting_until if state in (UNASSIGNED, WAITING, STALE_PROGRESS, LEASE_EXPIRED) else None
    if item.attention.question_with:
        until = None  # the open question matters more than an older deadline
    reason, obstacle = item.attention_reason, None
    if not asks and item.attention.owner_paused:
        reason = item.attention.pause_reason or reason
    elif item.attention.state == PAUSED:
        reason = _text((row.waiting_reason or "").strip()) or item.attention.pause_reason or reason
    if until and not asks and not item.attention.owner_paused:
        written = _text(row.waiting_reason)
        if until > now:
            reason = written or "Причина ожидания не указана"
        else:
            # Срок вышел: записанная причина остаётся, а нынешняя помеха карточки идёт отдельным полем.
            obstacle = reason if reason != written else None
            reason = written
    basis = None
    if until is not None and not asks and not item.attention.owner_paused:
        # Лимит подписки принадлежит исполнителю, а не задаче (docs/agent-room.md): основанием он не считается.
        basis = "missing" if not _text(row.waiting_reason) else "quota" if quota_only(row.waiting_reason) else None
    waits_for = waits.waits_for.get((row.room, row.task_id)) if waits else None
    if board_wait := item.attention.board_wait:
        label, reason, until = "Внешнее ожидание", _text(board_wait.reason), board_wait.until
        if ci := board_wait.ci:
            check = _text(f"{ci.repo}#{ci.pr} · {ci.check} · SHA {ci.head_sha[:9]}")
            waits_for = WaitsFor(kind="ci", check=check)
        elif waits_for is None or waits_for.kind == "time":
            waits_for = (WaitsFor(kind="owner") if board_wait.actor == "owner" else
                         WaitsFor(kind="external", agent=_text(board_wait.actor)))
    return QueueItem(
        room=row.room, task_id=row.task_id, task_number=row.public_number, title=_text(row.title) or row.task_id,
        project=row.project, area=area_of(row, rules or load_rules()),
        public_route=PublicRouteCard.from_task(row),
        priority=row.priority, state=state, state_label=label, state_since=since,
        board_stage=item.attention.board_stage or ("done" if state in (DONE, CANCELLED) else None),
        board_action=item.attention.board_action,
        estimate_pending=item.attention.estimate_pending,
        pm_work_estimate=item.attention.pm_work_estimate,
        attention_reason=reason, wait_obstacle=obstacle,
        waiting_until=until, wait_elapsed=not asks and not item.attention.owner_paused and until is not None and until <= now,
        closed_24h=is_closed_24h(item, now), created_at=row.created_at,
        asks_owner=asks, question_with=item.attention.question_with, owner_signal="question" if asks else "deferred" if item.attention.owner_paused else None,
        snoozed_until=item.attention.snoozed_until, next_checkpoint_at=row.next_checkpoint_at,
        age_s=_age(row.created_at, now),
        progress_text=_text(row.last_progress_text),
        progress_age_s=_age(row.last_progress_at, now), progress_at=row.last_progress_at if row.last_progress_text else None,
        holder=holder, responsible=_text(row.responsible), next_step=_text(row.next_action),
        remaining_hours=None if row.status in (DONE, CANCELLED) else row.estimate_hours,
        janitor=JanitorNote(**{**janitor, "reason": redact_view(janitor["reason"])})
        if janitor else None,
        waits_for=waits_for,
        held_since=waits.held_since.get((row.room, row.task_id)) if waits else None,
        batch=waits.batch.get((row.room, row.task_id)) if waits else None,
        batch_id=waits.batch_id.get((row.room, row.task_id)) if waits else None,
        depends_on=waits.depends_on.get((row.room, row.task_id)) if waits else None,
        review=waits.review.get((row.room, row.task_id)) if waits else None,
        steps=[CardStep(text=_text(step.get("text")) or "", done=bool(step.get("done")), ref=step.get("ref"))
               for step in row.steps or [] if isinstance(step, dict)] or None,
        wait_basis=basis)


async def queue_view(tab: str, now: datetime | None = None,
                     area: Area | None = None, project: str | None = None, *,
                     ignore_project_case: bool = False) -> QueueView:
    """Оба фильтра применяются до обрезки. active объединяет me и work из одного чтения."""
    now = now or utc_naive_now()
    tab = tab if tab in (*TABS, "active") else "work"
    rules = load_rules()
    async with get_session() as s:
        cursor = await live_repo.last_event_id(s)
        # ignore_project_case compares canonical keys: case, spaces and the muai alias of vera.
        predicate = await queue_filter(s, now - DONE_DAY, rules, area=area, project=project,
                                       ignore_project_case=ignore_project_case)

    tabs, closed = await load_queue(now, predicate=predicate)
    recent_done = tabs["done"]
    items = tabs["me"] + tabs["work"] if tab == "active" else tabs[tab]
    if tab == "done":
        # Доска показывает свежие закрытия. Приоритет старых и отменённых задач
        # не должен вытеснять их до применения фильтра в браузере.
        today = [i for i in recent_done if is_closed_24h(i, now)]
        today.sort(key=lambda i: (i.row.room, i.row.task_id))
        today.sort(key=lambda i: i.row.updated_at, reverse=True)
        archive = await load_archive(now, now - DONE_DAY, DONE_LIMIT - len(today), predicate=predicate)
        items = (today + archive)[:DONE_LIMIT]
    notes = await janitor_notes([(i.row.room, i.row.task_id) for i in items], now)
    projects = done_projects(recent_done, now, rules)
    return QueueView(generated_at=now, tab=tab, cursor=cursor,
                     counts={"work": len(tabs["work"]), "me": len(tabs["me"]), "done": closed},
                     done_day=done_day(projects),
                     done_projects=projects,
                     items=await with_passports([queue_item(i, now, rules, notes.get((i.row.room, i.row.task_id)))
                                                 for i in items], items))


def is_closed_24h(item: TaskItem, now: datetime) -> bool:
    at = item.attention.since
    return item.attention.state == DONE and at is not None and now - DONE_DAY <= at <= now


async def board_view(now: datetime | None = None) -> QueueView:
    now = now or utc_naive_now()
    async with get_session() as s:
        cursor = await live_repo.last_event_id(s)
    tabs, total = await load_board(now, cursor)
    rules = load_rules()
    items = tabs["me"] + tabs["work"]
    notes, waits = await gather(janitor_notes([(item.row.room, item.row.task_id) for item in items], now), board_waits(items, now, rules))
    projects = done_projects(tabs["done"], now, rules)
    shown = await with_passports(
        [queue_item(i, now, rules, notes.get((i.row.room, i.row.task_id)), waits) for i in items], items)
    return QueueView(
        generated_at=now, tab="active", cursor=cursor,
        counts={"me": len(tabs["me"]), "work": len(tabs["work"]), "done": total},
        done_day=done_day(projects), done_projects=projects, completed_count=total,
        items=await task_estimate.with_forecasts(shown, [item.row for item in items], now),
    )


def _parse_before(before: str) -> tuple[datetime, str, str]:
    try:
        parts = json.loads(base64.b64decode(before, altchars=b"-_", validate=True))
        if not isinstance(parts, list) or len(parts) != 3:
            raise ValueError
        if not all(isinstance(value, str) and value for value in parts):
            raise ValueError
        at, room, task_id = parts
        stamp = datetime.fromisoformat(at)
        if stamp.tzinfo is not None or len(room) > 128 or len(task_id) > 128:
            raise ValueError
        return stamp, room, task_id
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError("Некорректная страница завершённых задач") from exc


async def completed_view(before: str | None, now: datetime | None = None, *,
                         area: str = "", project: str = "", count_only: bool = False) -> CompletedQueue:
    now = now or utc_naive_now()
    scope = await display_scope(area, project)
    predicate = scope.predicate(RoomTaskRow.project)
    cursor = _parse_before(before) if before else None
    total = await filtered_completed_count(now, predicate) if count_only or area or project else None
    if count_only:
        return CompletedQueue(items=[], total=total)
    items, tail = await load_completed_page(now, cursor, COMPLETED_PAGE_SIZE, predicate=predicate)
    rules = load_rules()
    notes = await janitor_notes([(item.row.room, item.row.task_id) for item in items], now)
    following = None
    if tail is not None:
        value = json.dumps([tail.updated_at.isoformat(), tail.room, tail.task_id], ensure_ascii=False)
        following = base64.urlsafe_b64encode(value.encode()).decode()
    return CompletedQueue(
        items=await with_passports(
            [queue_item(item, now, rules, notes.get((item.row.room, item.row.task_id))) for item in items], items),
        next=following, total=total,
    )


def done_day(projects: dict[str, dict[str, int]]) -> dict[str, int]:
    """Use the same project totals for the overview and each area of the board."""
    return {key: sum(values.values()) for key, values in projects.items()}


def done_projects(done: list[TaskItem], now: datetime, rules: AreaRules) -> dict[str, dict[str, int]]:
    """Полное окно, включая проекты за пределами списка DONE_LIMIT и архива."""
    return project_counts((item.row for item in done if is_closed_24h(item, now)), rules)


def project_counts(rows: Iterable[RoomTaskRow | Row], rules: AreaRules) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {"all": {}, "work": {}, "personal": {}}
    for row in rows:
        project = row.project or ""
        for key in ("all", area_of(row, rules)):
            out[key][project] = out[key].get(project, 0) + 1
    return out


def _event(event: RoomTaskEventRow) -> EventView:
    return EventView(id=event.id, at=event.at, kind=event.kind, agent=event.agent, session=_text(event.session),
                     text=_text(event.text),
                     data=redact_tree(event.data) if event.data else None)


def _questions(questions: Questions) -> list[QuestionView]:
    return [QuestionView(
        qid=q.qid, asked_by=q.asked_by, question=redact_view(q.question), asked_at=q.asked_at,
        status=q.status,
        answered_instead=(stand_in(answers[-1].answered_by)
                          if answers and q.status in ("answered", "acked") else None),
        answers=[AnswerView(text=redact_view(a.text), by=a.answered_by, at=a.answered_at)
                 for a in answers]) for q, answers in questions]


def _actions(item: TaskItem, owner_paused: bool) -> list[str]:
    """Завершённой задаче действий нет. Паузу берём из журнала: этап «ответ получен»
    или «ждёт ответа» её заслоняет."""
    if item.row.status in (DONE, CANCELLED):
        return []  # по статусу, а не по этапу: у done с отправкой результата этап «ждёт»
    pause = "resume" if owner_paused else "pause"
    wait = ["wait_resolve"] if item.row.waiting_until is not None else []
    return ["continue", "snooze", pause, *wait, "cancel"]


async def task_journal(room: str, task_id: str, limit: int, before_id: int | None) -> tuple[list[EventView], int]:
    """One page of the card journal, oldest first, and the size of the whole journal."""
    async with get_session() as s:
        page = await tasks_repo.story_page(s, room, task_id, limit=limit, before_id=before_id)
        return [_event(e) for e in page], await tasks_repo.story_size(s, room, task_id)


async def task_card(room: str, task_id: str, now: datetime | None = None) -> TaskCard | None:
    now = now or utc_naive_now()
    found = await load_detail(room, task_id, now, recent_story=True)
    if found is None:
        return None
    item, events, questions = found
    row = item.row
    async with get_session() as s:
        owner_paused = (await pause_state(s, room, task_id))[BY_OWNER]
        number = await task_number(s, room, task_id)
        whole = await whole_step(s, room, task_id, row.next_action)
        journal = list(await task_effort.load_events(s, room, task_id, now))
        effort = await task_effort.task_effort(s, room, task_id, now, journal)
        estimate = await task_estimate.task_estimate(s, row, now, journal)
        linked = await linked_cards(s, row, load_rules())
        comments = await load_comments(s, room, task_id)
    notes = await janitor_notes([(room, task_id)], now)
    waits = await card_batch(row, events, now) or Waits()
    if wait := await card_wait(item, now, load_rules()):
        waits = replace(waits, waits_for={(room, task_id): wait})
    live = row.lease_holder and row.lease_until and row.lease_until > now
    shown = await with_passports([queue_item(item, now, janitor=notes.get((room, task_id)), waits=waits)], [item])
    if shown[0].board_stage == "work":
        shown[0].forecast_at = estimate.ready_at
    can_close = not live and row.status not in (DONE, CANCELLED)
    shown[0].task_number = number
    return TaskCard(
        task_number=number, linked=linked, **effort,
        estimate_hours=row.estimate_hours, estimate=estimate,
        handoff=None if item.attention.owner_paused or any(q.status in ("open", "answered") for q, _ in questions)
        else pm_handoff.options(row, now),
        question_close_version=row.fencing_token if can_close else None,
        item=shown[0], note=_text(row.note), brief=_text(whole if row.brief in (None, row.next_action) else row.brief),
        comments=[CommentView(id=e.id, at=e.at, text=_text(e.text), rework=bool((e.data or {}).get("rework")))
                  for e in comments],
        full_brief=_text(whole) if whole != row.next_action else None,
        responsible=_text(row.responsible),
        owner=row.owner, personal=is_personal(row), created_by=row.created_by, created_at=row.created_at,
        waiting_until=row.waiting_until, waiting_reason=_text(row.waiting_reason),
        actions=_actions(item, owner_paused), events=[_event(e) for e in events],
        questions=_questions(questions))
