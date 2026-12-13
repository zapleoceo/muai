"""Сводка пульта: поток задач, исполнители и SLA по дням — одним ответом."""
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
    SlaDay,
)
from dashboard.console.sla import TARGET_S

HOURS = 24
SLA_DAYS = 14
ONLINE = timedelta(minutes=15)
# служебные отправители журнала: не исполнители
NOT_EXECUTORS = frozenset({"owner", "office_dashboard", "veranda_bot", "system",
                           "e2e", "smoke", "watchdog"})
# проверки и сторожа пишут в журнал под своими именами: e2e-script, smoke-console, watchdog-office;
# префикс только с разделителем, чтобы «smokey» или «e2eagent» остались исполнителями
SERVICE_PREFIXES = ("e2e-", "smoke-", "watchdog-")


def is_executor(agent: str) -> bool:
    name = agent.lower()
    return name not in NOT_EXECUTORS and not name.startswith(SERVICE_PREFIXES)


def _hour(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0)


def flow(created: list[datetime], done: list[datetime], now: datetime) -> list[HourFlow]:
    start = _hour(now) - timedelta(hours=HOURS - 1)
    made, closed = Counter(map(_hour, created)), Counter(map(_hour, done))
    hours = [start + timedelta(hours=i) for i in range(HOURS)]
    return [HourFlow(hour=h, created=made[h], done=closed[h]) for h in hours]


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


def executors(leases: list[tuple[str, ActiveTask]], done: list[tuple[str | None, datetime]],
              seen: dict[str, datetime], now: datetime) -> list[Executor]:
    held: dict[str, list[ActiveTask]] = {}
    for agent, task in leases:
        held.setdefault(agent, []).append(task)
    week = now - timedelta(days=7)
    done_7d = Counter(agent for agent, at in done if agent and at >= week)
    agents = {a for a in set(held) | set(done_7d) | set(seen) if is_executor(a)}
    result = []
    for agent in agents:
        last = seen.get(agent)
        state = ("busy" if agent in held
                 else "online" if last is not None and now - last <= ONLINE else "offline")
        result.append(Executor(agent=agent, state=state, last_seen_at=last,
                               tasks=held.get(agent, []), done_7d=done_7d[agent]))
    order = {"busy": 0, "online": 1, "offline": 2}
    return sorted(result, key=lambda e: (order[e.state], -e.done_7d, e.agent))


async def overview() -> Overview:
    now = utc_naive_now()
    day = now - timedelta(hours=HOURS)
    async with get_session() as s:
        created = await overview_repo.created_since(s, day)
        done = await overview_repo.done_since(s, now - timedelta(days=7))
        seen = await overview_repo.last_seen(s, now - timedelta(days=7))
        leases = [(r.lease_holder, ActiveTask(room=r.room, task_id=r.task_id,
                                              title=redact_view(r.title or r.task_id)))
                  for r in await repo.live_leases(s, now)]
        pairs = await repo.created_and_first_claim(s, now - timedelta(days=SLA_DAYS))
    return Overview(
        generated_at=now, flow=flow(created, [at for _, at in done if at >= day], now),
        executors=executors(leases, done, seen, now),
        sla_days=sla_days(pairs, now))
