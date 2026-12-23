"""Расчёт числа серверных исполнителей по живым данным, только чтение:

    docker exec vera3-bot-telegram python -m vera_shared.office.executors.broker_scale_cli plan

Делает несколько замеров /proc (по умолчанию 3 раза с шагом 60 с — меньше расчёт не примет),
спрашивает у брокера ёмкость каждого исполнителя из OFFICE_BROKER_EXECUTORS (GET, прогонов не
ставит), считает в базе идущие аренды `broker-*` и открытые карточки проектов исполнителей.
Печатает N каждого исполнителя и причины. Ничего не пишет: ни в базу, ни брокеру, ни в .env."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy import func, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.canary import executor_projects
from vera_shared.office.executors.broker_config import configured_workers
from vera_shared.office.executors.broker_http import HttpBrokerJobs
from vera_shared.office.executors.broker_port import (
    BrokerAccount,
    BrokerCapacity,
    BrokerRefused,
)
from vera_shared.office.executors.broker_scale import (
    MIN_SAMPLES,
    ScaleBoard,
    configured_settings,
    read_host,
)
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.office.self_pickup import self_pickup_projects
from vera_shared.timeutil import utc_naive_now

ROOM = "main"


@dataclass
class Member:
    principal: str
    account_id: str
    static_parallel: int
    active: int
    last_capacity: BrokerCapacity | None
    last_account: BrokerAccount | None


async def _leases(principals: list[str]) -> Counter[str]:
    async with get_session() as s:
        rows = await s.execute(select(RoomTaskRow.lease_holder, func.count()).where(
            RoomTaskRow.room == ROOM, RoomTaskRow.lease_holder.in_(principals),
            RoomTaskRow.lease_until > utc_naive_now()).group_by(RoomTaskRow.lease_holder))
        return Counter({holder: n for holder, n in rows.all()})


async def _queue() -> Counter[str]:
    """Открытые карточки проектов, которые берут исполнители брокера, по проекту."""
    keys = set(self_pickup_projects()) | set(executor_projects())
    async with get_session() as s:
        rows = await s.execute(select(RoomTaskRow.project).where(
            RoomTaskRow.room == ROOM, RoomTaskRow.status == "open"))
        return Counter(k for (p,) in rows.all() if (k := project_key_or_none(p)) in keys)


async def report(samples: int, every_s: float) -> list[str]:
    settings = configured_settings()
    # при off цикл не мерит; здесь расчёт нужен в любом режиме и ничего не меняет
    board = ScaleBoard(replace(settings, mode="shadow"), sampler=read_host)
    for i in range(samples):
        board.sample(force=True)
        if i + 1 < samples:
            await asyncio.sleep(every_s)
    workers = configured_workers()
    lines = [f"режим {settings.mode}; потолок {settings.max_total}; "
             f"оценка прогона: память {settings.run_peak_mb:g} МБ, "
             f"запас {settings.reserve_mb:g} МБ, квота " +", ".join(f"{k} {v:g}%" for k, v in settings.run_quota.items())]
    queue = await _queue()
    lines.append("очередь: " + (", ".join(f"{k} {n}" for k, n in sorted(queue.items()))
                                or "открытых карточек нет")
                 + f"; разных проектов {len(queue)} (каталог проекта у брокера один)")
    if not workers:
        lines.append("OFFICE_BROKER_EXECUTORS пуст: исполнителей нет")
        return lines
    leases = await _leases([w.principal for w in workers])
    broker = HttpBrokerJobs()
    members: list[Member] = []
    for w in workers:
        try:
            cap: BrokerCapacity | None = await broker.capacity(w.capability)
        except BrokerRefused as exc:
            cap = None
            lines.append(f"{w.principal}: брокер не дал ёмкость ({exc.code})")
        members.append(Member(w.principal, w.account_id, w.max_parallel, leases[w.principal],
                              cap, cap.account if cap else None))
    for m in members:
        board.join(m)
    for m in members:
        plan = board.plan(m)
        lines.append(f"{m.principal} (учётка {m.account_id}, /n={m.static_parallel}, "
                     f"идёт {m.active}): {plan.text()}")
    lines.append(f"посчитано {datetime.now(UTC):%Y-%m-%d %H:%M} UTC, ничего не изменено")
    return lines


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="broker_scale_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="N серверных исполнителей и причины, только чтение")
    plan.add_argument("--samples", type=int, default=MIN_SAMPLES)
    plan.add_argument("--every", type=float, default=60.0, help="секунд между замерами")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    lines = asyncio.run(report(max(1, args.samples), max(0.0, args.every)))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
