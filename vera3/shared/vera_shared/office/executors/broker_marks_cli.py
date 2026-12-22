"""Незакрытые прогоны брокера из консоли сервера, только чтение:

    docker exec vera3-bot-telegram python -m vera_shared.office.executors.broker_marks_cli list

Правило «не закрыт» то же, что у ворот аренды (`broker_marks`). Закрывает прогон владелец на
странице карточки, здесь ничего не меняется."""
from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.executors.broker_marks import (
    has_live_mark,
    open_mark,
    run_name,
    submitter_of,
)

ROOM = "main"


async def open_runs(room: str = ROOM) -> list[str]:
    """Строка на карточку: номер, статус, прогон или ключ постановки, кто ставил, состояние."""
    lines: list[str] = []
    async with get_session() as s:
        rows = (await s.execute(select(RoomTaskRow.task_id, RoomTaskRow.status).where(
            RoomTaskRow.room == room, has_live_mark()).order_by(RoomTaskRow.task_id))).all()
        for task_id, status in rows:
            mark = await open_mark(s, room, task_id)
            if mark is None or mark.data is None:
                continue
            lines.append(f"{room}/{task_id} [{status}]: {run_name(mark)}, "
                         f"{mark.data['broker_run']['state']}, {submitter_of(mark)}")
    return lines


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="broker_marks_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    show = sub.add_parser("list", help="карточки с незакрытым прогоном брокера")
    show.add_argument("--room", default=ROOM)
    return parser


async def _run(args: argparse.Namespace) -> None:
    lines = await open_runs(args.room)
    print("\n".join(lines) or "незакрытых прогонов нет")


def main(argv: list[str] | None = None) -> None:
    asyncio.run(_run(_parser().parse_args(argv)))


if __name__ == "__main__":
    main()
