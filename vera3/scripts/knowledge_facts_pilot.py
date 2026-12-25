#!/usr/bin/env python
"""Пилот правил Wiki: ограниченный проход по истории, отчёт и отмена запуска.

    docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts brain-triage \\
        python /scripts/knowledge_facts_pilot.py report
        python /scripts/knowledge_facts_pilot.py run --events 300 [--from-id N]
        python /scripts/knowledge_facts_pilot.py undo --run N

`report` только читает. `run` пишет непроверенных кандидатов, модель не вызывает и флаги не читает. `undo` снимает
кандидатов запуска, о которых ещё не решили. Выводятся только числа. Нужны DATABASE_URL и миграция 150.
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy.exc import ProgrammingError
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.knowledge.facts_pass import MAX_EVENTS, NoSuchRun, run_pass, undo_run
from vera_shared.knowledge.facts_report import format_report, format_run, read_report


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Пилот правил Wiki")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("report")
    run = actions.add_parser("run")
    run.add_argument("--events", type=int, required=True, choices=range(1, MAX_EVENTS + 1), metavar=f"1..{MAX_EVENTS}")
    run.add_argument("--from-id", type=int, help="начать с этого events.id и идти к более старым")
    actions.add_parser("undo").add_argument("--run", type=int, required=True)
    return parser.parse_args(argv)


async def _act(args: argparse.Namespace) -> str:
    if args.action == "run":
        return format_run(await run_pass(args.events, args.from_id))
    if args.action == "undo":
        dropped, freed = await undo_run(args.run)
        return f"Запуск {args.run} отменён: снято кандидатов {dropped}, снова ждут прохода {freed}."
    return format_report(await read_report())


async def main(argv: list[str]) -> int:
    args = _parse(argv)
    await init_engine()
    try:
        print(await _act(args))
    except NoSuchRun:
        print("такого запуска нет или он уже отменён", file=sys.stderr)
        return 1
    except ProgrammingError:
        print("таблиц прохода нет: накатите миграцию 150", file=sys.stderr)
        return 1
    finally:
        await close_engine()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
