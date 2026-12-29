"""Import of the archived Studio staff.db: dry run, apply, schedules off, only policy and plan."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from dashboard.console.studio_team import state as st
from studio_kit import install_staff
from vera_shared.db import engine as db_engine

pytestmark = pytest.mark.asyncio
_OPEN: list[sqlite3.Connection] = []  # иначе сборщик мусора закроет базу и уберёт журнал WAL посреди копирования
_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "import_studio_state.py"


def _module():
    spec = importlib.util.spec_from_file_location("import_studio_state", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _archive(path: Path) -> Path:
    conn = sqlite3.connect(path, isolation_level=None)
    _OPEN.append(conn)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items(kind TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL, "
                 "PRIMARY KEY(kind,id))")
    rows = [("policy", f"staff-{i}", {"rev": 2, "role": "R", "limit": 8, "at": "2026-12-01"})
            for i in range(6)]
    rows += [("plan", f"plan-{i}", {"rev": 3, "title": "T", "enabled": True,
                                    "next": "2026-12-14T02:00:00+00:00", "steps": [], "at": "x"})
             for i in range(3)]
    rows += [("run", "r1", {"state": "done"}), ("attempt", "a1", {"job_id": 5})]
    conn.executemany("INSERT INTO items VALUES (?,?,?)",
                     [(k, i, json.dumps(b, ensure_ascii=False)) for k, i, b in rows])
    return path


@pytest.fixture
def script(sqlite_db, monkeypatch):
    monkeypatch.setattr(db_engine, "close_engine", AsyncMock())
    return _module()


async def test_dry_run_then_apply_only_policies_and_plans(script, tmp_path, capsys):
    path = _archive(tmp_path / "staff.db")
    assert await script.run([str(path)]) == 0
    out = capsys.readouterr().out
    assert "policy: 6 [" in out and "plan: 3 [" in out and "других видов: 2" in out
    assert "будет записано: новых 9" in out and "ничего не записано" in out
    assert "Расписания будут выключены для plan:plan-0" in out
    assert await st.rows("policy") == [] and await st.rows("plan") == []
    assert await script.run([str(path), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "записано: новых 9" in out
    assert "Расписания выключены для plan:plan-0, plan:plan-1, plan:plan-2" in out
    assert len(await st.rows("policy")) == 6 and (await st.policy("staff-0"))["limit"] == 8
    plans = await st.rows("plan")
    assert len(plans) == 3 and not any(p["enabled"] or p["next"] for p in plans)
    assert await st.rows("run") == [] and await st.rows("attempt") == []
    with sqlite3.connect(path) as source:
        assert source.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 11


async def test_repeated_apply_keeps_newer_items(script, tmp_path, capsys):
    path = _archive(tmp_path / "staff.db")
    await script.run([str(path), "--apply"])
    plan = await st.require("plan", "plan-0")
    await st.put("plan", "plan-0", {**plan, "rev": 4, "title": "Новее"})
    capsys.readouterr()
    assert await script.run([str(path), "--apply"]) == 0
    out = capsys.readouterr().out
    assert "skipped: newer in DB — plan:plan-0" in out and "новых 0" in out
    assert (await st.require("plan", "plan-0"))["title"] == "Новее"


async def test_newer_enabled_plan_keeps_its_schedule_and_is_reported(script, tmp_path, capsys):
    path = _archive(tmp_path / "staff.db")
    existing = await st.put("plan", "plan-0", {
        "rev": 4, "enabled": True, "next": "2030-02-01T08:30:00+00:00"})
    for flags, verb in (([], "будут выключены"), (["--apply"], "выключены")):
        assert await script.run([str(path), *flags]) == 0
        out = capsys.readouterr().out
        assert f"Расписания {verb} для plan:plan-1, plan:plan-2" in out
        assert "plan:plan-0 — расписание остаётся включённым в БД" in out
        assert "все выключены" not in out
        assert await st.require("plan", "plan-0") == existing


async def test_seed_needs_profiles_even_outside_the_steps(script, tmp_path, monkeypatch):
    from vera_shared.office.agents import builder

    agents = [{"agent_def_id": p["id"], "version": 1}
              for p in script.from_seed()["policy"] if p["id"] != "staff-luna"]
    monkeypatch.setattr(builder, "list_agent_defs", AsyncMock(return_value=agents))
    with pytest.raises(SystemExit, match="нет профиля E9 staff-luna"):
        await script.run([str(tmp_path / "missing.db"), "--from-seed", "--apply"])
    assert await st.rows("policy") == [] and await st.rows("plan") == []


async def test_missing_file_and_seed_fallback(script, tmp_path, capsys):
    missing = str(tmp_path / "nothing.db")
    assert await script.run([missing]) == 2
    assert await script.run([missing, "--from-seed"]) == 0
    out = capsys.readouterr().out
    assert "policy: 5 [" in out and "ожидалось" not in out and await st.rows("policy") == []
    with pytest.raises(SystemExit, match="нет профиля E9"):
        await script.run([missing, "--from-seed", "--apply"])
    assert await st.rows("plan") == []


async def test_seed_apply_pins_steps_to_e9(script, tmp_path):
    await install_staff()
    for kind in ("policy", "plan"):
        for row in await st.rows(kind):
            await st.put(kind, row["id"], {**row, "rev": 0})
    assert await script.run([str(tmp_path / "nothing.db"), "--from-seed", "--apply"]) == 0
    plan = await st.require("plan", "morning")
    assert not plan["enabled"] and all(s["version"] == 1 and s["policy"] == 1 for s in plan["steps"])
    assert (await st.policy("staff-atlas"))["limit"] is None
