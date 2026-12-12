"""Сводка пульта: поток задач, проекты, исполнители и SLA по дням — одним ответом."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.redact_view import redact_view
from vera_shared.timeutil import utc_naive_now

from dashboard.console import overview_repo, repo
from dashboard.console.overview_contracts import (
    ActiveTask,
    Executor,
    HourFlow,
    Overview,
    ProjectLoad,
    SlaDay,
)
from dashboard.console.sla import TARGET_S

HOURS = 24
SLA_DAYS = 14
ONLINE = timedelta(minutes=15)
TOP_PROJECTS = 6
NO_PROJECT = "Без проекта"
OTHER = "Другие"
# служебные отправители журнала: не исполнители
NOT_EXECUTORS = frozenset({"owner", "office_dashboard", "veranda_bot", "system"})


def _hour(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


def flow(created: list[datetime], done: list[datetime], now: datetime) -> list[HourFlow]:
    start = _hour(now) - timedelta(hours=HOURS - 1)
    made, closed = Counter(map(_hour, created)), Counter(map(_hour, done))
    hours = [start + timedelta(hours=i) for i in range(HOURS)]
    return [HourFlow(hour=h, created=made[h], done=closed[h]) for h in hours]


def projects(names: list[str | None]) -> list[ProjectLoad]:
    """Регистр не различается: «vera» и «Vera» — один проект."""
    labels: dict[str, str] = {}
    counts: Counter[str] = Counter()
    for name in names:
        label = (name or "").strip() or NO_PROJECT
        key = label.casefold()
        labels.setdefault(key, label)
        counts[key] += 1
    ranked = counts.most_common()
    top = [ProjectLoad(project=labels[k], open=n) for k, n in ranked[:TOP_PROJECTS]]
    rest = sum(n for _, n in ranked[TOP_PROJECTS:])
    return top + ([ProjectLoad(project=OTHER, open=rest)] if rest else [])


def sla_days(pairs: list[tuple[datetime, datetime | None]], now: datetime) -> list[SlaDay]:
    first = (now - timedelta(days=SLA_DAYS - 1)).replace(hour=0, minute=0, second=0,
                                                         microsecond=0)
    days = {first + timedelta(days=i): [0, 0] for i in range(SLA_DAYS)}
    for created, claimed in pairs:
        if claimed is None and (now - created).total_seconds() <= TARGET_S:
            continue
        bucket = days.get(created.replace(hour=0, minute=0, second=0, microsecond=0))
        if bucket is None:
            continue
        bucket[0] += 1
        if claimed is not None and (claimed - created).total_seconds() <= TARGET_S:
            bucket[1] += 1
    return [SlaDay(day=d, total=t, within=w) for d, (t, w) in days.items()]


def executors(leases: list[tuple[str, ActiveTask]], work: list[tuple[str, datetime]],
              done: list[tuple[str | None, datetime]], seen: dict[str, datetime],
              now: datetime) -> list[Executor]:
    start = _hour(now) - timedelta(hours=HOURS - 1)
    held: dict[str, list[ActiveTask]] = {}
    for agent, task in leases:
        held.setdefault(agent, []).append(task)
    activity: dict[str, list[int]] = {}
    for agent, at in work:
        slot = int((_hour(at) - start).total_seconds() // 3600)
        if 0 <= slot < HOURS:
            activity.setdefault(agent, [0] * HOURS)[slot] += 1
    week = now - timedelta(days=7)
    done_7d = Counter(agent for agent, at in done if agent and at >= week)
    agents = (set(held) | set(activity) | set(done_7d)) - NOT_EXECUTORS
    result = []
    for agent in agents:
        last = seen.get(agent)
        state = ("busy" if agent in held
                 else "online" if last is not None and now - last <= ONLINE else "offline")
        result.append(Executor(agent=agent, state=state, last_seen_at=last,
                               tasks=held.get(agent, []), done_7d=done_7d[agent],
                               activity=activity.get(agent, [0] * HOURS)))
    order = {"busy": 0, "online": 1, "offline": 2}
    return sorted(result, key=lambda e: (order[e.state], -sum(e.activity), e.agent))


async def overview() -> Overview:
    now = utc_naive_now()
    day = now - timedelta(hours=HOURS)
    async with get_session() as s:
        created = await overview_repo.created_since(s, day)
        done = await overview_repo.done_since(s, now - timedelta(days=7))
        names = await overview_repo.open_projects(s)
        work = await overview_repo.work_events(s, day)
        seen = await overview_repo.last_seen(s, now - timedelta(days=7))
        leases = [(r.lease_holder, ActiveTask(room=r.room, task_id=r.task_id,
                                              title=redact_view(r.title or r.task_id)))
                  for r in await repo.live_leases(s, now)]
        pairs = await repo.created_and_first_claim(s, now - timedelta(days=SLA_DAYS))
    return Overview(
        generated_at=now, flow=flow(created, [at for _, at in done if at >= day], now),
        projects=projects(names), executors=executors(leases, work, done, seen, now),
        sla_days=sla_days(pairs, now))
