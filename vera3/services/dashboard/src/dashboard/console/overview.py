"""Сводка пульта: поток задач, исполнители и SLA по дням — одним ответом."""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime, timedelta
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.batch_stages import Key, reserved
from vera_shared.office.name_book import (
    actor_names,
    name_key,
    overview_name_data,
    tell_apart,
)
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard.console import overview_repo, repo
from dashboard.console.overview_contracts import (
    ActiveTask,
    Executor,
    HourFlow,
    Overview,
    RegisteredExecutor,
    SlaDay,
)
from dashboard.console.overview_repo import Actor, actor
from dashboard.console.registrations import current_registrations, session_models
from dashboard.console.sla import TARGET_S
from dashboard.console.timeline import populate_timeline, role_activity
from dashboard.console.writer_kind import KIND_WINDOW, is_executor
from dashboard.poll_read import PollRead

WINDOW = timedelta(hours=24)
HOURS = 25  # 23 полных часа и два края окна, включая текущий час.
SLA_DAYS = 14
ONLINE = timedelta(minutes=15)
READ_CONCURRENCY = 3  # соединений пула на одну сводку


def _hour(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


def flow(created: list[datetime], done: list[datetime], now: datetime) -> list[HourFlow]:
    since = now - WINDOW
    start = _hour(since)
    made = Counter(_hour(at) for at in created if since <= at <= now)
    closed = Counter(_hour(at) for at in done if since <= at <= now)
    hours = [start + timedelta(hours=i) for i in range(HOURS)]
    return [HourFlow(hour=h, created=made[h], done=closed[h]) for h in hours]


def sla_days(pairs: list[tuple[datetime, datetime | None]], now: datetime) -> list[SlaDay]:
    first = (now - timedelta(days=SLA_DAYS - 1)).replace(hour=0, minute=0, second=0,
                                                         microsecond=0)
    days = {first + timedelta(days=i): [0, 0, 0] for i in range(SLA_DAYS)}
    for created, claimed in pairs:
        if claimed is None and (now - created).total_seconds() <= TARGET_S:
            continue
        bucket = days.get(created.replace(hour=0, minute=0, second=0, microsecond=0))
        if bucket is None:
            continue
        bucket[0] += 1
        bucket[2] += int(claimed is not None)
        if claimed is not None and (claimed - created).total_seconds() <= TARGET_S:
            bucket[1] += 1
    return [SlaDay(day=d, total=t, within=w, claimed=a) for d, (t, w, a) in days.items()]


def _names(key: Actor) -> tuple[str, str | None]:
    return (key, None) if isinstance(key, str) else key


def executors(leases: list[tuple[Actor, ActiveTask]], done: list[tuple[Actor | None, datetime]],
              seen: dict[Actor, datetime], now: datetime,
              kinds: dict[str, frozenset[str]] | None = None,
              assignments: list[ActiveTask] | None = None,
              waiting: Collection[Key] = ()) -> list[Executor]:
    """waiting: карточки из leases, работа по которым ещё не началась."""
    kinds = kinds or {}
    held: dict[Actor, list[ActiveTask]] = defaultdict(list)
    later: dict[Actor, list[ActiveTask]] = defaultdict(list)
    for key, task in leases:
        (later if (task.room, task.task_id) in waiting else held)[key].append(task)
    week = now - timedelta(days=7)
    done_7d = Counter(key for key, at in done if key and week <= at <= now)
    actors = {k for k in set(held) | set(later) | set(done_7d) | set(seen)
              if is_executor(_names(k)[0], kinds.get(_names(k)[0]))}
    # responsible — свободная метка. Не создавать по ней фиктивную сессию
    # и не приписывать задачу сразу нескольким одноимённым участникам.
    labels: dict[str, list[Actor]] = defaultdict(list)
    # При наличии dot/Dot метка DOT принадлежит явной сессии.
    # Строки dot/NULL по-прежнему видны отдельно и сохраняют свою историю.
    named = {agent for agent, session in map(_names, actors)
             if session and session.casefold() == agent.casefold()}
    for key in actors:
        agent, session = _names(key)
        if session or agent not in named:
            labels[(session or agent).casefold()].append(key)
    assigned: dict[Actor, list[ActiveTask]] = defaultdict(list)
    for task in assignments or []:
        matches = labels.get((task.responsible or "").strip().casefold(), [])
        if len(matches) == 1:
            assigned[matches[0]].append(task)
    result = []
    for key in actors:
        agent, session = _names(key)
        last = seen.get(key)
        online = last is not None and now - ONLINE <= last <= now
        state = "busy" if key in held else "online" if online else "offline"
        result.append(Executor(agent=agent, session=session, state=state, online=online,
                               last_seen_at=last, tasks=held[key], reserved=later[key], assigned=assigned[key],
                               done_7d=done_7d[key]))
    order = {"busy": 0, "online": 1, "offline": 2}
    return sorted(result, key=lambda e: (order[e.state], -e.done_7d, e.agent, e.session or ""))


async def _read[T](gate: asyncio.Semaphore, query: Callable[..., Awaitable[T]], *args: Any) -> T:
    async with gate, get_session() as s:
        return await query(s, *args)


async def _registered(gate: asyncio.Semaphore, now: datetime, desk: bool) -> list[RegisteredExecutor]:
    """Свои копии: сводка дописывает имена и ленту, а снимок общий с экраном «Агенты»."""
    async with gate:
        rows = await current_registrations(now, desk)
    return [row.model_copy(update={"activity": list(row.activity)}) for row in rows if row.on_desk]


async def _tasks(gate: asyncio.Semaphore, now: datetime) -> tuple[
        list[RoomTaskRow], dict[Actor, tuple[str, str, str]], list[RoomTaskRow], set[Key]]:
    async with gate, get_session() as s:
        leases = await repo.live_leases(s, now)
        live = [row for row, _ in leases]
        return (live, await overview_repo.environments(s, live), await overview_repo.assigned_tasks(s),
                await reserved(s, leases, now))


# Presence, registry and timeline changes need not advance the task journal.
# Share concurrent reads only. A subsequent refresh must see those changes.
_snapshot = {desk: PollRead[Overview](ttl=0) for desk in (False, True)}


async def overview(desk: bool = False) -> Overview:
    """`desk`: без дневных графиков и давно ушедших сессий, от них остаются только модели."""
    return await _snapshot[desk].get(lambda: _build_overview(desk))


async def _nothing(*_: Any) -> list[Any]:
    return []


async def _build_overview(desk: bool) -> Overview:
    now = utc_naive_now()
    day, week = now - WINDOW, now - timedelta(days=7)
    # Чтения не зависят друг от друга и идут одновременно, но не больше READ_CONCURRENCY
    # соединений разом: десять сразу забирали весь пул службы (3 + 7) у остальных запросов.
    gate = asyncio.Semaphore(READ_CONCURRENCY)
    (created, done, seen, kinds, registered, pairs, (book, busy), sessions, receipts,
     (live, environments, assigned_rows, waiting), models) = await asyncio.gather(
        _read(gate, _nothing if desk else overview_repo.created_since, day), _read(gate, overview_repo.done_since, week),
        _read(gate, overview_repo.last_seen, week),
        _read(gate, overview_repo.writer_kinds, now - KIND_WINDOW),
        _registered(gate, now, desk),
        _read(gate, _nothing if desk else repo.created_and_first_claim, now - timedelta(days=SLA_DAYS)),
        _read(gate, overview_name_data, now), _read(gate, overview_repo.current_sessions),
        _read(gate, role_activity, now), _tasks(gate, now),
        _read(gate, session_models if desk else _nothing, now))
    leases = [(actor(r.lease_holder, r.holder_session),
               ActiveTask(room=r.room, task_id=r.task_id, title=redact_view(r.title or r.task_id),
                          brief=overview_repo.task_brief(r),
                          last_progress_at=r.last_progress_at,
                          responsible=redact_view(r.responsible) if r.responsible else None))
              for r in live]
    assigned = [ActiveTask(room=r.room, task_id=r.task_id, title=redact_view(r.title or r.task_id),
                           responsible=redact_view(r.responsible),
                           held=bool(r.lease_holder and r.lease_until and r.lease_until > now))
                for r in assigned_rows]
    people = executors(leases, done, seen, now, kinds, assigned, waiting)
    actors = {(person.agent, person.session) for person in people}
    actors.update((row.principal, row.session_name) for row in registered if row.session_name)
    names = tell_apart(await actor_names(book, actors), busy)
    alive = {r.reference: r for r in registered if r.alive}
    for person in people:
        person.name = names.get(name_key(person.agent, person.session))
        env = environments.get(actor(person.agent, person.session))
        if env:
            person.runtime, person.machine = redact_view(env[0]), redact_view(env[1])
            person.registration_reference = env[2]
        ref, _ = sessions.get(actor(person.agent, person.session), (None, None))
        ref = ref or (env[2] if env else None)
        if ref and ref in alive and (not env or env[2] == ref):
            person.registration_reference = ref
            person.confirmed = True
            person.online = True
            if person.state == "offline":
                person.state = "online"
    for row in registered:
        row.label = names.get(name_key(row.principal, row.session_name), row.label) if row.session_name else row.label
    await populate_timeline(registered, sessions, now)
    return Overview(
        generated_at=now, models=models,
        flow=[] if desk else flow(created, [at for _, at in done if at >= day], now),
        executors=people, registrations=registered, role_activity=receipts,
        sla_days=[] if desk else sla_days(pairs, now))
