"""Run the SELECT of each Office view against marked, unmarked and legacy cards."""
import re
import sqlite3
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).resolve().parents[2] / "infra" / "migrations"


@pytest.mark.parametrize("view", ["tasks", "task_events", "broker_runs", "task_dispatch"])
def test_upgrade_and_rollback_visibility(view):
    with sqlite3.connect(":memory:") as db:
        db.execute("ATTACH ':memory:' AS public")
        for filename, expected in (
            ("168_office_ro_task_visibility.sql", {"marked", "ordinary", "legacy"}),
            ("rollback/168_office_ro_task_visibility.down.sql", {"ordinary"}),
        ):
            sql = (MIGRATIONS / filename).read_text(encoding="utf-8")
            query = re.search(rf"VIEW office_ro\.{view} .*? AS\s+(SELECT .*?);", sql, re.S)[1]
            columns, source = query.split("FROM public.", 1)
            table = source.split()[0]
            fields = [field.strip().split(".")[-1] for field in columns.removeprefix("SELECT ").split(",")]
            if filename.startswith("168"):
                db.execute("CREATE TABLE public.room_tasks (room, task_id, personal)")
                for key, mark in (("marked", True), ("ordinary", False), ("legacy", None)):
                    db.execute("INSERT INTO public.room_tasks VALUES ('main', ?, ?)", (key, mark))
                if table == "room_tasks":
                    for field in fields:
                        if field not in {"room", "task_id"}:
                            db.execute(f"ALTER TABLE public.room_tasks ADD COLUMN {field}")
                else:
                    db.execute(f"CREATE TABLE public.{table} ({', '.join(fields)})")
                    db.execute(f"INSERT INTO public.{table} (room, task_id) SELECT room, task_id FROM public.room_tasks")
            assert {row[0] for row in db.execute(f"SELECT task_id FROM ({query})")} == expected
