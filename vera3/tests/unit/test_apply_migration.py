"""apply_migration.sh и INVALID-индексы: свой перестраивает, чужой останавливает накат до начала.

CREATE INDEX CONCURRENTLY, прерванный снаружи, оставляет невалидный индекс, а
повторный накат с IF NOT EXISTS его молча пропускает. Без проверки такая
миграция попадала бы в schema_migrations как успешная (ревью 13.09.2026).
Скрипт гоняется по-настоящему, docker подменён.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "apply_migration.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


def _run(tmp_path: Path, *, invalid: str, heals: bool = True, **extra: str) -> tuple[subprocess.CompletedProcess[str], str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "sql.log"
    log.touch()
    (tmp_path / "invalid").write_bytes(invalid.encode())
    drop = f': > "{(tmp_path / "invalid").as_posix()}"' if heals else ":"
    stub = f"""#!/bin/bash
q="${{@: -1}}"
case "$q" in
  *to_regclass*) echo t ;;
  *"FROM schema_migrations WHERE version"*) echo f ;;
  *indisvalid*) cat "{(tmp_path / "invalid").as_posix()}" ;;
  *"DROP INDEX"*) echo "$q" >> "{log.as_posix()}"; {drop} ;;
  *INSERT*) echo "$q" >> "{log.as_posix()}" ;;
  *) echo "FILE $(cat)" >> "{log.as_posix()}"; echo "строка таблицы" ;;
esac
exit 0
"""
    (bindir / "docker").write_bytes(stub.encode())
    (bindir / "flock").write_bytes(b"#!/bin/bash\nexit ${TEST_LOCK_BUSY:-0}\n")
    for name in ("docker", "flock"):
        (bindir / name).chmod(0o755)
    mig = tmp_path / "029_usage_log_created_at_index.sql"
    mig.write_text("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_usage_created_at ON usage_log (created_at);\n",
                   encoding="utf-8")
    env = {**os.environ, "PYTHON": Path(sys.executable).as_posix(), "DEPLOY_LOG_DIR": (tmp_path / "logs").as_posix(),
           "LOCK_FILE": (tmp_path / "lock").as_posix(), **extra,
           "PATH": f"{bindir.as_posix()}{os.pathsep}{os.environ['PATH']}"}
    done = subprocess.run(["bash", str(SCRIPT), str(mig)], capture_output=True, encoding="utf-8",
                          text=True, env=env, timeout=60)
    assert "строка таблицы" not in done.stdout + done.stderr
    return done, log.read_text(encoding="utf-8")


def test_own_unfinished_index_is_dropped_before_the_retry(tmp_path):
    done, sql = _run(tmp_path, invalid="ix_usage_created_at")
    assert done.returncode == 0, done.stderr
    assert sql.index("DROP INDEX CONCURRENTLY") < sql.index("FILE") < sql.index("INSERT INTO schema_migrations")
    assert "SET lock_timeout = '5min'" in sql[sql.index("FILE"):]


def test_index_left_invalid_is_not_recorded(tmp_path):
    done, sql = _run(tmp_path, invalid="ix_usage_created_at", heals=False)
    assert done.returncode == 1
    assert "INSERT" not in sql


def test_foreign_invalid_index_stops_before_the_file_runs(tmp_path):
    done, sql = _run(tmp_path, invalid="ix_foreign")
    assert done.returncode == 1
    assert "ix_foreign" in done.stderr
    assert sql == ""


def test_clean_run_is_recorded(tmp_path):
    done, sql = _run(tmp_path, invalid="")
    assert done.returncode == 0
    assert "INSERT INTO schema_migrations" in sql


def test_file_under_a_temporary_name_is_refused(tmp_path):
    """Копия миграции под именем «034b.sql» записала бы в учёт версию, которой
    нет в репозитории, — монитор потом тревожил дважды в сутки (26.09.2026)."""
    mig = tmp_path / "034b.sql"
    mig.write_text("SELECT 1;\n", encoding="utf-8")
    done = subprocess.run(["bash", str(SCRIPT), str(mig)], capture_output=True,
                          text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 1
    assert "нет такой миграции в репозитории" in done.stderr


def test_a_running_deploy_stops_a_manual_run(tmp_path):
    done, sql = _run(tmp_path, invalid="", TEST_LOCK_BUSY="1")
    assert done.returncode == 15
    assert "деплой уже идёт" in done.stdout
    assert sql == ""


def test_the_deploy_does_not_wait_for_its_own_lock(tmp_path):
    done, sql = _run(tmp_path, invalid="", TEST_LOCK_BUSY="1", VERA3_DEPLOY_LOCK_HELD="1")
    assert done.returncode == 0, done.stderr
    assert "INSERT INTO schema_migrations" in sql


@pytest.mark.skipif(shutil.which("flock") is None, reason="нужен настоящий flock")
def test_the_real_lock_is_shared_with_the_deploy(tmp_path):
    lock = SCRIPT.parents[1] / "infra" / "deploy_lock.sh"
    # exit $? в конце: без него bash подменяет себя последней командой и сам отпускает замок
    script = 'source "$1"; take_lock; unset VERA3_DEPLOY_LOCK_HELD; bash -c \'source "$1"; take_lock\' x "$1"; exit $?'
    done = subprocess.run(["bash", "-c", script, "x", str(lock)], capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "LOCK_FILE": str(tmp_path / "lock")}, timeout=60)
    assert done.returncode == 15, done.stdout + done.stderr
