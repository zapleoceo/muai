"""Workspace для проверки доступа к проекту из консоли сервера, только для владельца:

    docker exec vera3-bot-telegram python -m vera_shared.office.registry.access_workspaces_cli \\
        register --workspace ws-acer-vera --project vera --repo zapleoceo/muai \\
        --principal claude --machine acer --path D:/Projects/Vera-office \\
        --by dima --reason "…"
    docker exec vera3-bot-telegram python -m vera_shared.office.registry.access_workspaces_cli show
    docker exec vera3-bot-telegram python -m vera_shared.office.registry.access_workspaces_cli \\
        revoke --workspace ws-acer-vera --by dima --reason "…"
"""
from __future__ import annotations

import argparse
import asyncio

from vera_shared.office.registry.access_workspaces_service import (
    WorkspaceGrant,
    list_workspaces,
    register_workspace,
    revoke_workspace,
)

ROOM = "main"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="access_workspaces_cli")
    sub = parser.add_subparsers(dest="command", required=True)
    reg = sub.add_parser("register", help="разрешить workspace; изменить нельзя, только отозвать")
    reg.add_argument("--workspace", required=True)
    reg.add_argument("--room", default=ROOM)
    reg.add_argument("--project", required=True)
    reg.add_argument("--repo", required=True, help="owner/name на github.com")
    reg.add_argument("--principal", required=True)
    reg.add_argument("--machine", required=True)
    reg.add_argument("--path", required=True, help="абсолютный путь checkout на машине")
    rev = sub.add_parser("revoke", help="отозвать; пробы и результаты удаляются")
    rev.add_argument("--workspace", required=True)
    for p in (reg, rev):
        p.add_argument("--by", required=True)
        p.add_argument("--reason", required=True)
    sub.add_parser("show", help="все workspace")
    return parser


async def _run(args: argparse.Namespace) -> None:
    if args.command == "register":
        await register_workspace(WorkspaceGrant(
            args.workspace, args.room, args.project, args.repo, args.principal, args.machine,
            args.path), by=args.by, reason=args.reason)
        print(f"{args.workspace}: registered")
        return
    if args.command == "revoke":
        done = await revoke_workspace(args.workspace, by=args.by, reason=args.reason)
        print(f"{args.workspace}: {'revoked' if done else 'not found or already revoked'}")
        return
    for w in await list_workspaces():
        state = f"revoked {w.revoked_at:%Y-%m-%d %H:%M}" if w.revoked_at else "live"
        print(f"{w.workspace_id} [{state}] {w.room}/{w.project_key}={w.repo} "
              f"{w.principal}@{w.machine} {w.path} (by {w.created_by})")


def main(argv: list[str] | None = None) -> None:
    asyncio.run(_run(_parser().parse_args(argv)))


if __name__ == "__main__":
    main()
