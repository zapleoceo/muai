"""Расчёт числа серверных исполнителей по живым данным, только чтение:

    docker exec vera3-bot-telegram python -m vera_shared.office.executors.broker_scale_cli plan

Делает несколько замеров /proc (по умолчанию 3 раза с шагом 60 с — меньше расчёт не примет),
спрашивает у брокера ёмкость каждого исполнителя из OFFICE_BROKER_EXECUTORS (GET, прогонов не
ставит), читает из базы занятые места и открытые карточки проектов исполнителей.
Печатает N каждого исполнителя и причины. Ничего не пишет: ни в базу, ни брокеру, ни в .env."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatch.canary import executor_projects
from vera_shared.office.executors.broker_http import HttpBrokerJobs
from vera_shared.office.executors.broker_port import (
    BrokerAccount,
    BrokerCapacity,
    BrokerRefused,
)
from vera_shared.office.executors.broker_quota import Login
from vera_shared.office.executors.broker_scale import ScaleBoard
from vera_shared.office.executors.broker_scale_host import MIN_SAMPLES, read_host
from vera_shared.office.executors.broker_scale_settings import configured_settings
from vera_shared.office.executors.developer_settings import current_workers
from vera_shared.office.routing.project_key import access_key_or_none
from vera_shared.office.self_pickup import self_pickup_projects

ROOM = "main"


@dataclass
class _Member:
    principal: str
    login: Login
    static_parallel: int
    active: int
    last_capacity: BrokerCapacity | None
    last_account: BrokerAccount | None
    capacity_at: datetime | None


async def _queue() -> Counter[str]:
    """Открытые карточки проектов, которые берут исполнители брокера, по проекту."""
    keys = set(self_pickup_projects()) | set(executor_projects())
    async with get_session() as s:
        rows = await s.execute(select(RoomTaskRow.project).where(
            RoomTaskRow.room == ROOM, RoomTaskRow.status == "open"))
        return Counter(k for (p,) in rows.all() if (k := access_key_or_none(p)) in keys)


async def report(samples: int, every_s: float) -> list[str]:
    settings = configured_settings()
    # при off цикл не мерит; здесь расчёт нужен в любом режиме и ничего не меняет
    board = ScaleBoard(replace(settings, mode="shadow"), sampler=read_host)
    for i in range(samples):
        board.sample(force=True)
        if i + 1 < samples:
            await asyncio.sleep(every_s)
    workers = await current_workers()
    lines = [f"режим {settings.mode}; потолок {settings.max_total}; "
             f"оценка прогона: память {settings.run_peak_mb:g} МБ, "
             f"запас {settings.reserve_mb:g} МБ, квота "
             + ", ".join(f"{k} {v:g}%" for k, v in settings.run_quota.items())]
    queue = await _queue()
    lines.append("очередь: " + (", ".join(f"{k} {n}" for k, n in sorted(queue.items()))
                                or "открытых карточек нет")
                 + f"; разных проектов {len(queue)} (каталог проекта у брокера один)")
    if not workers:
        lines.append("OFFICE_BROKER_EXECUTORS пуст: исполнителей нет")
        return lines
    await board.refresh(force=True)
    held = Counter(board.load.held if board.load else ())
    broker = HttpBrokerJobs()
    members: list[_Member] = []
    for w in workers:
        try:
            cap: BrokerCapacity | None = await broker.capacity(w.capability)
        except BrokerRefused as exc:
            cap = None
            lines.append(f"{w.principal}: брокер не дал ёмкость ({exc.code})")
        members.append(_Member(w.principal, (w.capability.removeprefix("agent:"), w.account_id),
                               w.max_parallel, held[w.principal],
                               cap, cap.account if cap else None, datetime.now(UTC)))
    for m in members:
        board.join(m)
    for m in members:
        plan = board.plan(m)
        lines.append(f"{m.principal} (учётка {'/'.join(m.login)}, /n={m.static_parallel}, "
                     f"занято {m.active}): {plan.text()}")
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
