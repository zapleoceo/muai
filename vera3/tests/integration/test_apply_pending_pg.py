"""apply_pending_migrations.sh настоящим psql: накат, учёт и отказ ждать занятую таблицу."""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PSQL = shutil.which("psql") or shutil.which("psql", path=os.environ.get("PGBIN"))

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.skipif(PSQL is None and not os.environ.get("CI"), reason="нужен psql (в CI есть всегда)"),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def dsn():
    """Своя пустая база с учётом миграций."""
    import asyncpg

    url = make_url(TEST_DB_URL).set(drivername="postgresql")
    name = f"{url.database}_pending"
    admin = await asyncpg.connect(url.render_as_string(hide_password=False))
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{name}"')
        dsn = url.set(database=name).render_as_string(hide_password=False)
        db = await asyncpg.connect(dsn)
        await db.execute("CREATE TABLE schema_migrations (version text PRIMARY KEY, applied_at timestamptz DEFAULT now(),"
                         " note text); INSERT INTO schema_migrations VALUES ('001_base'); CREATE TABLE busy (id int)")
        await db.close()
        yield dsn
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    finally:
        await admin.close()


async def _run(root: Path, dsn: str) -> tuple[int, str]:
    env = {**os.environ, "PATH": f"{(root / 'bin').as_posix()}{os.pathsep}{os.environ['PATH']}",
           "MIGRATION_LOCK_TIMEOUT": "300ms", "VERA3_DEPLOY_LOCK_HELD": "1",
           "PYTHON": Path(sys.executable).as_posix(), "DEPLOY_LOG_DIR": (root / "logs").as_posix()}
    proc = await asyncio.create_subprocess_exec(
        "bash", str(root / "scripts" / "apply_pending_migrations.sh"), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    return proc.returncode, out.decode("utf-8", "replace")


def _tree(root: Path, dsn: str, files: dict[str, str] | None = None) -> None:
    for name in ("scripts", "bin", "infra/migrations"):
        (root / name).mkdir(parents=True)
    for name in ("apply_pending_migrations.sh", "apply_migration.sh", "migration_lib.sh", "migration_scan.py", "private_log.sh"):
        shutil.copy(SCRIPTS / name, root / "scripts" / name)
    shutil.copy(SCRIPTS.parent / "infra" / "deploy_lock.sh", root / "infra")
    # docker exec [-i] vera3-postgres psql -U vera -d vera …: адрес контейнера отбрасываем.
    stub = ('#!/bin/bash\nwhile [ "$1" != "-d" ]; do shift; done; shift 2\n'
            f'exec "{Path(PSQL or "psql").as_posix()}" -X -d "{dsn}" "$@"\n')
    (root / "bin" / "docker").write_bytes(stub.encode())
    (root / "bin" / "docker").chmod(0o755)
    for name, sql in (files or {"001_base": "SELECT 1/0;", "002_table": "CREATE TABLE added (id int);",
                      "003_busy": "ALTER TABLE busy ADD COLUMN note text;", "004_last": "CREATE TABLE last (id int);"}).items():
        (root / "infra/migrations" / f"{name}.sql").write_bytes(f"{sql}\n".encode())


async def test_pending_stop_on_a_locked_table_and_finish_later(dsn, tmp_path):
    import asyncpg

    _tree(tmp_path, dsn)
    db, writer = await asyncpg.connect(dsn), await asyncpg.connect(dsn)
    versions = "SELECT array_agg(version ORDER BY version) FROM schema_migrations"
    try:
        lock = writer.transaction()
        await lock.start()
        await writer.execute("INSERT INTO busy VALUES (1)")
        code, out = await _run(tmp_path, dsn)
        assert code == 1, out
        assert "lock timeout" in out
        assert "003_busy не накатилась" in out
        assert await db.fetchval(versions) == ["001_base", "002_table"]
        assert await db.fetchval("SELECT to_regclass('last')") is None
        await lock.rollback()

        code, out = await _run(tmp_path, dsn)
        assert code == 0, out
        assert await db.fetchval(versions) == ["001_base", "002_table", "003_busy", "004_last"]
    finally:
        await writer.close()
        await db.close()


SECRET = "zapiska-4417"


@pytest.mark.parametrize(("sql", "state"), [
    ("CREATE UNIQUE INDEX ux ON private (note);", "23505"),
    ("CREATE TABLE strict (note text CHECK (length(note) < 3)); INSERT INTO strict SELECT note FROM private;", "23514"),
    ("SELECT note FROM private; SELECT 1/0;", "22012"),
    ("DO $$ DECLARE n text; BEGIN SELECT note INTO n FROM private LIMIT 1; RAISE WARNING 'w %', n;"
     " RAISE EXCEPTION 'e %', n; END $$;", "P0001"),
    ("SELECT note::int FROM private;", "22P02"),
    ("SELECT note FROM private;", None),
])
async def test_no_row_value_reaches_the_public_log(dsn, tmp_path, sql, state):
    import asyncpg

    _tree(tmp_path, dsn, {"001_base": "SELECT 1;", "002_rows": sql})
    db = await asyncpg.connect(dsn)
    await db.execute(f"CREATE TABLE private (note text); INSERT INTO private VALUES ('{SECRET}'), ('{SECRET}')")
    await db.close()
    code, out = await _run(tmp_path, dsn)
    assert SECRET not in out
    assert code == (1 if state else 0), out
    [log] = (tmp_path / "logs").iterdir()
    assert SECRET in log.read_text(encoding="utf-8")   # для разбора на сервере текст сохранён
    if state:
        assert f"002_rows, код {state}" in out
        assert log.name in out
    if os.name != "nt":
        assert (log.stat().st_mode & 0o777, log.parent.stat().st_mode & 0o777) == (0o600, 0o700)
