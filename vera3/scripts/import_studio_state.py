#!/usr/bin/env python
"""Перенос правил и процессов Студии r04 из архивного staff.db в console_studio_items (084).

    python import_studio_state.py /import/staff.db              # сухой прогон: БД только читает
    python import_studio_state.py /import/staff.db --apply      # записать
    python import_studio_state.py /нет/файла --from-seed --apply # из seed.ROLES / seed.FLOWS

Переносятся только `policy` (ожидается 6) и `plan` (ожидается 3). Запись с тем же видом и id,
уже лежащая в БД, не заменяется, если её rev не меньше архивного ("skipped: newer in DB"). Запуски, попытки и события
остаются в архиве. Расписания выключаются у записываемых процессов (enabled=false, next=null).
Пропущенные процессы сохраняют настройки из БД.
Исходный файл не меняется: он, -wal и -shm копируются во временный каталог, читается копия.

В проде (образ дашборда, скрипт и архив — смонтированные тома, Студия r04 остановлена):

    docker compose run --rm --no-deps -v /var/www/vera3/scripts:/scripts \\
        -v /opt/vera-studio/state:/import:ro dashboard \\
        python /scripts/import_studio_state.py /import/staff.db

Регламент — docs/vera-studio.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from dashboard.console.studio_team import seed
from vera_shared.db import studio_state as st

KINDS = ("policy", "plan")
EXPECTED = {"policy": 6, "plan": 3}
Row = dict[str, Any]


def read_archive(path: Path) -> tuple[dict[str, list[Row]], int]:
    """(документы по видам, сколько записей других видов пропущено)."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "staff.db"
        for suffix in ("", "-wal", "-shm"):
            source = Path(str(path) + suffix)
            if source.exists():
                shutil.copy2(source, Path(str(copy) + suffix))
        conn = sqlite3.connect(copy)
        try:
            records = conn.execute("SELECT kind, id, body FROM items").fetchall()
        finally:
            conn.close()
    found: dict[str, list[Row]] = {kind: [] for kind in KINDS}
    skipped = 0
    for kind, key, body in records:
        if kind not in found:
            skipped += 1
            continue
        found[kind].append({**json.loads(body), "id": key})
    return found, skipped


def from_seed() -> dict[str, list[Row]]:
    now = st.clock()
    policies = [{**p.model_dump(), "rev": 1, "at": now, "id": key} for key, p in seed.seed_policies()]
    plans = [{**p.model_dump(), "rev": 1, "at": now, "id": key, "next": None}
             for key, p in seed.seed_plans()]
    return {"policy": policies, "plan": plans}


def schedules_off(plans: list[Row]) -> list[Row]:
    return [{**plan, "enabled": False, "next": None} for plan in plans]


async def pin_seed_steps(found: dict[str, list[Row]]) -> None:
    """Шаги из seed получают версии профилей E9; без профиля staff-* перенос не начинается."""
    from vera_shared.office.agents import builder

    agents = {a["agent_def_id"]: a for a in await builder.list_agent_defs("vera")}
    revs = {p["id"]: p["rev"] for p in found["policy"]}
    # A staff member can receive handoffs without appearing in the starter plans.
    missing = sorted(revs.keys() - agents.keys())
    if missing:
        raise SystemExit(f"нет профиля E9 {', '.join(missing)}: перенос отменён")
    for plan in found["plan"]:
        for step in plan["steps"]:
            if step["agent"] not in agents:
                raise SystemExit(f"нет профиля E9 {step['agent']}: перенос отменён")
            step.update(version=agents[step["agent"]]["version"], policy=revs[step["agent"]])


async def merge(found: dict[str, list[Row]], *, write: bool) -> dict[str, list[str]]:
    """Insert new items; replace only when the archived rev is strictly newer than the DB one."""
    outcome: dict[str, list[str]] = {"insert": [], "replace": [], "skip": [], "enabled": []}
    async with st.atomic():
        for kind in KINDS:
            for body in found[kind]:
                current = await st.find(kind, body["id"])
                name = f"{kind}:{body['id']}"
                if current is not None and current.get("rev", 0) >= body.get("rev", 0):
                    outcome["skip"].append(name)
                    if kind == "plan" and current.get("enabled"):
                        outcome["enabled"].append(name)
                    continue
                outcome["replace" if current else "insert"].append(name)
                if write:
                    await st.put(kind, body["id"], body)
    return outcome


def report(found: dict[str, list[Row]], skipped: int, expected: dict[str, int]) -> None:
    for kind in KINDS:
        ids = ", ".join(sorted(b["id"] for b in found[kind]))
        note = "" if len(found[kind]) == expected[kind] else f" — ожидалось {expected[kind]}"
        print(f"{kind}: {len(found[kind])}{note} [{ids}]")
    print(f"пропущено записей других видов: {skipped}")


def report_merge(outcome: dict[str, list[str]], *, write: bool) -> None:
    verb = "записано" if write else "будет записано"
    print(f"{verb}: новых {len(outcome['insert'])}, заменено более старых {len(outcome['replace'])}")
    plans = [name for key in ("insert", "replace") for name in outcome[key]
             if name.startswith("plan:")]
    if plans:
        state = "выключены" if write else "будут выключены"
        print(f"Расписания {state} для {', '.join(plans)}")
    for name in outcome["enabled"]:
        print(f"{name} — расписание остаётся включённым в БД")
    for name in outcome["skip"]:
        print(f"skipped: newer in DB — {name}")


async def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", type=Path)
    parser.add_argument("--apply", action="store_true", help="записать (по умолчанию — сухой прогон)")
    parser.add_argument("--from-seed", action="store_true", help="если файла нет — из seed")
    args = parser.parse_args(argv)
    if args.path.is_file():
        found, skipped = read_archive(args.path)
    elif args.from_seed:
        found, skipped = from_seed(), 0
        print(f"{args.path} не найден — правила и процессы из seed")
    else:
        print(f"нет файла {args.path}; для восстановления из seed добавьте --from-seed", file=sys.stderr)
        return 2
    found["plan"] = schedules_off(found["plan"])
    # EXPECTED описывает архив r04; состав seed меняется вместе с кодом.
    report(found, skipped, EXPECTED if args.path.is_file() else {k: len(v) for k, v in found.items()})
    from vera_shared.db.engine import close_engine, init_engine

    await init_engine()
    try:
        if args.apply and not args.path.is_file():
            await pin_seed_steps(found)
        outcome = await merge(found, write=args.apply)
    finally:
        await close_engine()
    report_merge(outcome, write=args.apply)
    if not args.apply:
        print("сухой прогон: ничего не записано, для записи добавьте --apply")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
