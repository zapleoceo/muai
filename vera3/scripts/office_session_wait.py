"""Фоновая команда живой сессии Claude для канарейки Офиса (A): держит маяк сессии и
выходит, когда клиент исполнителя передал ей принятую задачу — это будит сессию.

    python vera3/scripts/office_session_wait.py --session <id> --workspace <путь> --projects Office

Выход 0 — задача передана (строка `office task: …` с подсказкой, как забрать аренду);
3 — истёк --timeout без задачи. Маяк удаляется при любом выходе. Только stdlib."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

from executor_sessions import (
    BEACON_EVERY_S,
    SESSIONS_DIR,
    Beacon,
    beacon_path,
    take_task,
    write_beacon,
)
from room_env import load_env, require
from room_registration import register_listener

PICKUP_HINT = ("use this registered session and its acknowledged instance for "
               "room_task_claim(task_id, instance=<your handle>, takeover=true)")


def wait(session: str, workspace: str, projects: tuple[str, ...], timeout_s: float, *,
         root: Path = SESSIONS_DIR, clock: Callable[[], float] = time.time,
         sleep: Callable[[float], None] = time.sleep) -> dict[str, object] | None:
    deadline = clock() + timeout_s
    try:
        while clock() < deadline:
            write_beacon(Beacon(session, workspace, projects, os.getpid(), clock()), root)
            task = take_task(session, root)
            if task is not None:
                return task
            sleep(BEACON_EVERY_S)
        return None
    finally:
        beacon_path(session, root).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="office_session_wait")
    parser.add_argument("--session", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--projects", required=True, help="через запятую")
    parser.add_argument("--timeout", type=float, default=3600.0)
    args = parser.parse_args(argv)
    projects = tuple(p.strip() for p in args.projects.split(",") if p.strip())
    load_env()
    register_listener(os.getenv("VERA_MCP_URL", "https://dima.veranda.my/mcp"), require("ROOM_MCP_TOKEN"), args.session)
    task = wait(args.session, str(Path(args.workspace).resolve()), projects, args.timeout)
    if task is None:
        return 3
    print(f"office task: {json.dumps(task, ensure_ascii=False)}; {PICKUP_HINT}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
