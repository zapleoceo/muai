"""vera-restore-drill.sh: временная база создаётся и удаляется скриптом, рабочая только читается."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "vera-restore-drill.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "win32",
    reason="нужен bash и GNU coreutils (Linux)",
)

# Подставной docker: базы — файлы в $FAKE/db/<имя>, счётчики — $FAKE/counts/<live|copy>.
# Каждый вызов пишется в $FAKE/calls: тест проверяет, что рабочую базу только читали.
FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE/calls"
[ "$1" = exec ] || exit 1
shift
[ "$1" = -i ] && shift
shift   # контейнер
tool=$1; shift
db_of() { while [ "$#" -gt 0 ]; do [ "$1" = -d ] && { echo "$2"; return; }; shift; done; }
case "$tool" in
  python) echo "${!#}" >> "$FAKE/office"; exit 0 ;;
  createdb) name=${!#}; touch "$FAKE/db/$name"; exit 0 ;;
  dropdb) name=${!#}; rm -f "$FAKE/db/$name"; [ -z "${FAKE_DROP_FAIL:-}" ] || touch "$FAKE/db/$name"; exit 0 ;;
  pg_restore) cat > /dev/null; [ -z "${FAKE_RESTORE_FAIL:-}" ] || { echo "pg_restore: error: boom" >&2; exit 1; }; exit 0 ;;
  psql)
    db=$(db_of "$@"); sql="$*"
    case "$sql" in
      *pg_database*) name=${sql##*datname = \'}; name=${name%%\'*}
                     [ -e "$FAKE/db/$name" ] && echo 1; exit 0 ;;
    esac
    case "$sql" in *"BEGIN TRANSACTION READ ONLY"*) ;; *) exit 9 ;; esac
    table=${sql##*FROM }; table=${table%% *}
    if [ "$db" = vera ]; then src=live; else src=copy; fi
    line=$(grep -E "^$table " "$FAKE/counts/$src") || { echo "ERROR: no table" >&2; exit 1; }
    echo "${line#* }" ;;
  *) exit 1 ;;
esac
"""


def _setup(tmp: Path, live: dict[str, int], copy: dict[str, int]) -> dict[str, str]:
    fake = tmp / "fake"
    for d in ("db", "counts"):
        (fake / d).mkdir(parents=True)
    (fake / "db" / "vera").touch()
    for name, counts in (("live", live), ("copy", copy)):
        (fake / "counts" / name).write_text(
            "".join(f"{t} {n}\n" for t, n in counts.items()), encoding="utf-8")
    bindir = tmp / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text(FAKE_DOCKER, encoding="utf-8")
    docker.chmod(0o755)
    return dict(os.environ, FAKE=str(fake), PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
                DRILL_TABLES="events usage_log", DRILL_INFO_TABLES="event_embeddings",
                TMPDIR=str(tmp))


def _run(tmp: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    dump = tmp / "vera.dump"
    if not dump.exists():
        dump.write_bytes(b"PGDMP-synthetic")
    return subprocess.run(["bash", str(SCRIPT), "--dump", str(dump), *args], env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=30)


def _left_dbs(tmp: Path) -> list[str]:
    return sorted(p.name for p in (tmp / "fake" / "db").iterdir())


def _live_calls(tmp: Path) -> list[str]:
    calls = (tmp / "fake" / "calls").read_text(encoding="utf-8").splitlines()
    return [c for c in calls if " -d vera " in c and "pg_database" not in c]


def test_matching_copy_reports_ok_to_office_and_drops_temp_db(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1000, "usage_log": 50, "event_embeddings": 900},
                 {"events": 990, "usage_log": 50, "event_embeddings": 0})
    r = _run(tmp_path, env)
    assert r.returncode == 0, r.stdout + r.stderr
    office = (tmp_path / "fake" / "office").read_text(encoding="utf-8")
    assert "Учебное восстановление: ОК" in office
    assert "events 990/1000" in office and "event_embeddings 0 (не сверяется)" in office
    assert _left_dbs(tmp_path) == ["vera"]
    calls = (tmp_path / "fake" / "calls").read_text(encoding="utf-8")
    assert "createdb -U vera vera_restore_drill_" in calls
    assert "dropdb -U vera --if-exists vera_restore_drill_" in calls
    live = _live_calls(tmp_path)
    assert live and all("BEGIN TRANSACTION READ ONLY" in c for c in live)
    assert "pg_restore -U vera -d vera " not in calls


def test_large_gap_and_empty_table_fail(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1000, "usage_log": 50},
                 {"events": 800, "usage_log": 0})
    r = _run(tmp_path, env, "--no-report")
    assert r.returncode == 1
    assert "events: копия 800, рабочая 1000 (больше 5%)" in r.stdout
    assert "usage_log: в копии пусто при 50 в рабочей" in r.stdout
    assert not (tmp_path / "fake" / "office").exists()
    assert _left_dbs(tmp_path) == ["vera"]


def test_restore_error_still_drops_temp_db(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1}, {"events": 1})
    env["FAKE_RESTORE_FAIL"] = "1"
    r = _run(tmp_path, env, "--no-report")
    assert r.returncode == 1
    assert "не восстановилась" in r.stdout and "boom" in r.stdout
    assert _left_dbs(tmp_path) == ["vera"]


def test_sha_mismatch_stops_before_any_database_work(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1}, {"events": 1})
    r = _run(tmp_path, env, "--no-report", "--sha256", "0" * 64)
    assert r.returncode == 2 and "sha256" in r.stdout
    assert not (tmp_path / "fake" / "calls").exists()
    good = hashlib.sha256(b"PGDMP-synthetic").hexdigest()
    assert _run(tmp_path, env, "--no-report", "--sha256", good).returncode == 0


def test_undropped_temp_db_is_reported(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1}, {"events": 1})
    env["FAKE_DROP_FAIL"] = "1"
    r = _run(tmp_path, env, "--no-report")
    assert r.returncode == 1 and "не удалена" in r.stdout
