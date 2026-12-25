"""Метки миграций: что выкладка накатит сама, что пропустит и на чём остановится."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


def _found(tmp_path: Path, sql: str) -> list[str]:
    file = tmp_path / "x.sql"
    file.write_bytes(sql.encode())
    done = subprocess.run(["bash", "-c", 'set -euo pipefail; source "$1"; destructive_statements "$2"', "bash",
                           (SCRIPTS / "migration_lib.sh").as_posix(), file.as_posix()],
                          capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.splitlines()


@pytest.mark.parametrize("sql", [
    "drop table users;", "ALTER TABLE a\n  DROP COLUMN b;", "ALTER TABLE a DROP b;",
    "ALTER TABLE a DROP IF EXISTS b;", "TRUNCATE a;", "DELETE FROM a WHERE id = 1;",
    "DO $$ BEGIN EXECUTE 'DROP TABLE a'; END $$;", "SELECT 'x -- y'; DROP TABLE a;", "DROP SCHEMA s CASCADE;",
])
def test_data_removal_is_noticed(tmp_path, sql):
    assert _found(tmp_path, sql)


@pytest.mark.parametrize("sql", [
    "-- DROP TABLE users;\nSELECT 1;", "SELECT 1; -- откат: DELETE FROM a", "DROP INDEX i;", "DROP TRIGGER t ON a;",
    "ALTER TABLE a DROP CONSTRAINT c;", "ALTER TABLE a ALTER COLUMN b DROP NOT NULL, ALTER b DROP DEFAULT;",
    "CREATE TABLE a (b int REFERENCES c ON DELETE CASCADE);", "ALTER TABLE a ADD COLUMN dropped int;",
])
def test_additive_sql_is_not_blocked(tmp_path, sql):
    assert _found(tmp_path, sql) == []


def _apply(tmp_path: Path, files: dict[str, str], ledger: str = "001_base") -> tuple[int, str]:
    """Настоящий apply_pending_migrations.sh; накат одного файла подменён печатью имени."""
    scripts, folder, bindir = tmp_path / "scripts", tmp_path / "migrations", tmp_path / "bin"
    for path in (scripts, folder, bindir):
        path.mkdir()
    for name in ("apply_pending_migrations.sh", "migration_lib.sh"):
        shutil.copy(SCRIPTS / name, scripts / name)
    (scripts / "apply_migration.sh").write_bytes(b'echo "applied $(basename "$1" .sql)"\n')
    (bindir / "docker").write_bytes(f"#!/bin/bash\necho '{ledger}'\n".encode())
    (bindir / "docker").chmod(0o755)
    for name, sql in files.items():
        (folder / f"{name}.sql").write_bytes(f"{sql}\n".encode())
    done = subprocess.run(["bash", str(scripts / "apply_pending_migrations.sh")], capture_output=True, text=True,
                          encoding="utf-8", timeout=30, env={
                              **os.environ, "TODAY": "2026-12-25", "MIGRATIONS_DIR": folder.as_posix(),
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
    assert "003_drop удаляет данные" in out


def test_marked_removal_is_applied(tmp_path):
    code, out = _apply(tmp_path, {"002_drop": "-- destructive-ok: таблица пуста с 01.12\nDROP TABLE a;"})
    assert (code, out.strip()) == (0, "applied 002_drop")


def test_nothing_pending_and_empty_ledger(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert _apply(tmp_path / "a", {"001_base": "SELECT 1;"}) == (0, "ненакатанных миграций нет\n")
    code, out = _apply(tmp_path / "b", {"001_base": "SELECT 1;"}, ledger="")
    assert code == 1
    assert "учёт миграций пуст" in out
