"""Допуски проектов из консоли сервера, только для владельца:

    docker exec vera3-bot-telegram python -m vera_shared.office.routing.grants_cli \\
        set --project Vera --principals claude,codex --by dima --reason "…"
    docker exec vera3-bot-telegram python -m vera_shared.office.routing.grants_cli \\
        show --project Vera
    docker exec vera3-bot-telegram python -m vera_shared.office.routing.grants_cli \\
        rule --task-type default --candidates primary --by dima --reason "…"
"""
from __future__ import annotations

import argparse
import asyncio

from vera_shared.office.routing.grants_service import (
    project_grant_history,
    set_project_grants,
)
from vera_shared.office.routing.rules_service import set_routing_rule

ROOM = "main"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="grants_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    put = sub.add_parser("set", help="записать новую версию допуска")
    put.add_argument("--room", default=ROOM)
    put.add_argument("--project", required=True)
    put.add_argument("--principals", default="", help="через запятую; пусто — никому")
    put.add_argument("--by", required=True)
    put.add_argument("--reason", required=True)
    show = sub.add_parser("show", help="все версии допуска проекта")
    show.add_argument("--room", default=ROOM)
    show.add_argument("--project", required=True)
    rule = sub.add_parser("rule", help="новая версия правила маршрутизации")
    rule.add_argument("--task-type", default="default")
    rule.add_argument("--candidates", required=True, help="tier через запятую, по порядку")
    rule.add_argument("--by", required=True)
    rule.add_argument("--reason", required=True)
    return parser


async def _run(args: argparse.Namespace) -> None:
    if args.command == "set":
        principals = [p.strip() for p in args.principals.split(",") if p.strip()]
        version = await set_project_grants(room=args.room, project=args.project,
                                           principals=principals, changed_by=args.by,
                                           reason=args.reason)
        print(f"{args.room}/{args.project} v{version}: {', '.join(principals) or '—'}")
        return
    if args.command == "rule":
        version = await set_routing_rule(task_type=args.task_type,
                                         candidates=args.candidates.split(","),
                                         changed_by=args.by, reason=args.reason)
        print(f"rule {args.task_type} v{version}: {args.candidates}")
        return
    for g in await project_grant_history(args.room, args.project):
        print(f"{g.project} v{g.version} {g.created_at:%Y-%m-%d %H:%M} {g.changed_by}: "
              f"{', '.join(g.principals) or '—'} ({g.reason})")


def main(argv: list[str] | None = None) -> None:
    asyncio.run(_run(_parser().parse_args(argv)))


if __name__ == "__main__":
    main()
