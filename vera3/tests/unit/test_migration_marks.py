"""Метки миграций: что выкладка накатит сама, что пропустит и на чём остановится."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


def _apply(tmp_path: Path, files: dict[str, str], ledger: str = "001_base") -> tuple[int, str]:
    """Настоящий apply_pending_migrations.sh; накат одного файла подменён печатью имени."""
    scripts, folder, bindir = tmp_path / "scripts", tmp_path / "migrations", tmp_path / "bin"
    for path in (scripts, folder, bindir, tmp_path / "infra"):
        path.mkdir(exist_ok=True)
    shutil.copy(SCRIPTS.parent / "infra" / "deploy_lock.sh", tmp_path / "infra")
    for name in ("apply_pending_migrations.sh", "migration_lib.sh", "migration_scan.py"):
        shutil.copy(SCRIPTS / name, scripts / name)
    (scripts / "pre_migration_backup.sh").write_bytes(b'echo "copy before $# files"\n')
    (scripts / "pre_migration_prune.sh").write_bytes(b'echo "old copies pruned"\n')
    (scripts / "apply_migration.sh").write_bytes(b'echo "applied $(basename "$1" .sql)"\n')
    (bindir / "docker").write_bytes(f"#!/bin/bash\necho '{ledger}'\n".encode())
    (bindir / "docker").chmod(0o755)
    for name, sql in files.items():
        (folder / f"{name}.sql").write_bytes(f"{sql}\n".encode())
    done = subprocess.run(["bash", str(scripts / "apply_pending_migrations.sh")], capture_output=True, text=True,
                          encoding="utf-8", timeout=30, env={
                              **os.environ, "PYTHON": Path(sys.executable).as_posix(), "TODAY": "2026-12-25", "MIGRATIONS_DIR": folder.as_posix(),
                              "VERA3_DEPLOY_LOCK_HELD": "1",
                              "PATH": f"{bindir.as_posix()}{os.pathsep}{os.environ['PATH']}"})
    return done.returncode, done.stdout


def test_deferred_is_skipped_until_its_date(tmp_path):
    code, out = _apply(tmp_path, {"002_later": "-- deferred-until: 2026-12-31\nDROP TABLE a;",
                                  "003_past": "-- deferred-until: 2026-12-24\nSELECT 1;", "004_now": "SELECT 1;"})
    assert code == 0
    assert "отложена, пропускаю: 002_later" in out
    assert [line for line in out.splitlines() if line.startswith("applied")] == ["applied 003_past", "applied 004_now"]


def test_unmarked_removal_blocks_everything_before_the_first_file(tmp_path):
    code, out = _apply(tmp_path, {"002_ok": "SELECT 1;", "003_drop": "-- destructive-ok:\nDROP TABLE a;"})
    assert code == 3   # метка без причины не считается
    assert "applied" not in out
    assert "003_drop: нет метки" in out


def test_change_that_breaks_the_previous_code_is_blocked(tmp_path):
    code, out = _apply(tmp_path, {"002_rename": "-- destructive-ok: не та метка\nALTER TABLE a RENAME TO b;"})
    assert code == 3
    assert "breaks-previous-ok: alter table a rename to b" in out


def test_unreadable_file_is_not_applied(tmp_path):
    """Сканер упал — это не «опасного нет»."""
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "003_bad.sql").write_bytes(b"SELECT 1; -- \xff\n")
    code, out = _apply(tmp_path, {"002_ok": "SELECT 1;"})
    assert code == 1
    assert "applied" not in out


def test_marked_removal_is_applied(tmp_path):
    code, out = _apply(tmp_path, {"002_drop": "-- destructive-ok: таблица пуста с 01.12\nDROP TABLE a;"})
    assert (code, out.strip()) == (0, "copy before 1 files\napplied 002_drop\nold copies pruned")


def test_nothing_pending_and_empty_ledger(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert _apply(tmp_path / "a", {"001_base": "SELECT 1;"}) == (0, "ненакатанных миграций нет\n")
    code, out = _apply(tmp_path / "b", {"001_base": "SELECT 1;"}, ledger="")
    assert code == 4
    assert "учёт миграций пуст" in out
