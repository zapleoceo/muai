"""vera-restore-drill.sh: копия восстанавливается в отдельном контейнере, рабочий только читается."""

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "vera-restore-drill.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "win32",
    reason="нужен bash и GNU coreutils (Linux)",
)

# Подставной docker: временные контейнеры — файлы в $FAKE/containers, числа строк —
# $FAKE/counts/<live|copy>. Каждый вызов пишется в $FAKE/calls.
FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "$*" >> "$FAKE/calls"
cmd=$1; shift
case "$cmd" in
  ps) ls "$FAKE/containers"; exit 0 ;;
  rm) shift 2; [ -n "${FAKE_RM_FAIL:-}" ] || for c in "$@"; do rm -f "$FAKE/containers/$c"; done; exit 0 ;;
  inspect) echo sha256:live-image; exit 0 ;;
  info) echo "$FAKE"; exit 0 ;;
  run) while [ "$1" != --name ]; do shift; done; touch "$FAKE/containers/$2"; exit 0 ;;
  exec) ;;
  *) exit 1 ;;
esac
while :; do case "$1" in -i) shift ;; -e) shift 2 ;; *) break ;; esac; done
container=$1 tool=$2; shift 2
sql=${!#}
case "$tool" in
  python) echo "$sql" >> "$FAKE/office" ;;
  pg_isready) [ -e "$FAKE/containers/$container" ] ;;
  pg_restore)
    cat > /dev/null
    [ -z "${FAKE_RESTORE_ERR:-}" ] || { printf '%s\n' "$FAKE_RESTORE_ERR" >&2; exit 1; }
    if [ -n "${FAKE_RESTORE_HANGS:-}" ]; then
      touch "$FAKE/restoring"
      while [ -e "$FAKE/containers/$container" ]; do sleep 0.1; done
      exit 137
    fi ;;
  psql)
    case "$sql" in *pg_total_relation_size*) echo "${FAKE_LIVE_BYTES:-1048576}"; exit 0 ;; esac
    if [ "$container" = vera3-postgres ]; then src=live; else src=copy; fi
    line=$(grep -E "^${sql##* } " "$FAKE/counts/$src") || exit 1
    echo "${line#* }" ;;
  *) exit 1 ;;
esac
"""
FAKE_DF = r"""#!/usr/bin/env bash
echo "Filesystem 1M-blocks Used Available Capacity Mounted"
free=${FAKE_DISK_MB:-17000}
[ ! -e "$FAKE/restoring" ] || free=${FAKE_DISK_LATER_MB:-$free}
echo "/dev/fake 40000 1 $free 50% /"
"""


def _setup(tmp: Path, live: dict[str, int], copy: dict[str, int]) -> dict[str, str]:
    fake, bindir = tmp / "fake", tmp / "bin"
    for d in (fake / "containers", fake / "counts", bindir):
        d.mkdir(parents=True)
    for name, counts in (("live", live), ("copy", copy)):
        (fake / "counts" / name).write_text(
            "".join(f"{t} {n}\n" for t, n in counts.items()), encoding="utf-8")
    for name, body in (("docker", FAKE_DOCKER), ("df", FAKE_DF)):
        tool = bindir / name
        tool.write_text(body, encoding="utf-8", newline="\n")
        tool.chmod(0o755)
    (tmp / "meminfo").write_text("MemTotal: 8000000 kB\nMemAvailable: 3000000 kB\n")
    (tmp / "vera.dump").write_bytes(b"PGDMP-synthetic")
    return dict(os.environ, FAKE=str(fake), PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
                DRILL_TABLES="events usage_log", DRILL_INFO_TABLES="event_embeddings",
                DRILL_LOCK=str(tmp / "drill.lock"), DRILL_MEMINFO=str(tmp / "meminfo"))


def _cmd(tmp: Path, *args: str) -> list[str]:
    return ["bash", str(SCRIPT), "--dump", str(tmp / "vera.dump"), *args]


def _run(tmp: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(_cmd(tmp, *args), env=env, capture_output=True, text=True,
                          encoding="utf-8", timeout=30)


def _left(tmp: Path) -> list[str]:
    return [p.name for p in (tmp / "fake" / "containers").iterdir()]


def _calls(tmp: Path) -> list[str]:
    log = tmp / "fake" / "calls"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _wait_restoring(tmp: Path) -> None:
    for _ in range(150):
        if (tmp / "fake" / "restoring").exists():
            return
        time.sleep(0.1)
    raise AssertionError("восстановление не началось")


def test_copy_is_restored_in_its_own_limited_container(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1000, "usage_log": 50, "event_embeddings": 900},
                 {"events": 990, "usage_log": 50, "event_embeddings": 0})
    r = _run(tmp_path, env)
    assert r.returncode == 0, r.stdout + r.stderr
    office = (tmp_path / "fake" / "office").read_text(encoding="utf-8")
    assert "Учебное восстановление: ОК" in office
    assert "events 990/1000" in office and "event_embeddings 0 (не сверяется)" in office
    assert _left(tmp_path) == []

    calls = _calls(tmp_path)
    (run,) = [c for c in calls if c.startswith("run ")]
    for part in ("--rm", "--pull never", "--network none", "--memory 768m", "--memory-swap 768m",
                 "--cpus 1", "--oom-score-adj 1000", "--log-driver none",
                 "--label vera.restore-drill=1", "--entrypoint timeout sha256:live-image"):
        assert part in run
    live = [c for c in calls if c.startswith("exec") and " vera3-postgres " in c]
    assert live and all("default_transaction_read_only=on" in c and " psql " in c for c in live)
    (restore,) = [c for c in calls if "pg_restore" in c]
    assert restore.startswith("exec -i vera-restore-drill-")


@pytest.mark.parametrize(("extra", "words"), [
    ({"FAKE_DISK_MB": "6000"}, "мало места: свободно 6000 МБ, нужно 6145 МБ"),
    ({"FAKE_LIVE_BYTES": str(20 * 1024**3)}, "мало места"),
    ({"FAKE_LIVE_BYTES": "oops"}, "не измерены"),
    ({"DRILL_MEMORY_RESERVE_MB": "4000"}, "мало памяти: свободно 2929 МБ, нужно 4768 МБ"),
])
def test_without_spare_resources_nothing_starts(tmp_path: Path, extra: dict, words: str) -> None:
    env = _setup(tmp_path, {"events": 1}, {"events": 1})
    r = _run(tmp_path, env | extra)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "НЕ ПРОВЕРЕНО" in r.stdout and words in r.stdout
    assert "НЕ ПРОВЕРЕНО" in (tmp_path / "fake" / "office").read_text(encoding="utf-8")
    assert not [c for c in _calls(tmp_path) if c.startswith("run ")]


@pytest.mark.parametrize(("extra", "words"), [
    ({"FAKE_DISK_LATER_MB": "5000"}, "свободного места осталось 5000 МБ"),
    ({"DRILL_MAX_S": "1"}, "не уложилось в 1 с"),
])
def test_running_restore_is_stopped(tmp_path: Path, extra: dict, words: str) -> None:
    env = _setup(tmp_path, {"events": 1}, {"events": 1})
    r = _run(tmp_path, env | {"FAKE_RESTORE_HANGS": "1"} | extra, "--no-report")
    assert r.returncode == 3 and words in r.stdout, r.stdout + r.stderr
    assert _left(tmp_path) == []


def test_sigterm_removes_container(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1}, {"events": 1}) | {"FAKE_RESTORE_HANGS": "1"}
    p = subprocess.Popen(_cmd(tmp_path, "--no-report"), env=env, stdout=subprocess.PIPE)
    _wait_restoring(tmp_path)
    assert _left(tmp_path) != []
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=20)
    assert p.returncode == 143 and "прервано" in out.decode()
    assert _left(tmp_path) == []


def test_second_run_waits_for_nobody_and_touches_nothing(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1, "usage_log": 1}, {"events": 1, "usage_log": 1})
    first = subprocess.Popen(_cmd(tmp_path, "--no-report"), env=env | {"FAKE_RESTORE_HANGS": "1"},
                             stdout=subprocess.DEVNULL)
    _wait_restoring(tmp_path)
    before = _left(tmp_path)
    r = _run(tmp_path, env, "--no-report")
    assert r.returncode == 3 and "уже идёт другое учение" in r.stdout
    assert _left(tmp_path) == before != []
    first.terminate()
    first.wait(timeout=20)


def test_leftover_is_found_by_label_and_removed(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1, "usage_log": 1}, {"events": 1, "usage_log": 1})
    (tmp_path / "fake" / "containers" / "old").touch()
    assert _run(tmp_path, env, "--no-report").returncode == 0
    assert _left(tmp_path) == []
    calls = _calls(tmp_path)
    assert calls[0] == "ps -aq --filter label=vera.restore-drill=1"
    assert calls[1] == "rm -f -v old"


def test_undeleted_container_is_reported(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1, "usage_log": 1}, {"events": 1, "usage_log": 1})
    r = _run(tmp_path, env | {"FAKE_RM_FAIL": "1"}, "--no-report")
    assert r.returncode == 1 and "контейнер не удалён" in r.stdout


@pytest.mark.parametrize("args", [["--dump"], ["--dump", ""], ["--dump", "x", "--sha256"],
                                  ["--dump", "x", "--sha256", "xyz"], ["--what"], []])
def test_bad_arguments_fail_at_once(tmp_path: Path, args: list[str]) -> None:
    env = _setup(tmp_path, {}, {})
    r = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, timeout=10)
    assert r.returncode == 2
    assert _calls(tmp_path) == []


@pytest.mark.parametrize(("error", "code", "kind"), [
    ('pg_restore: error: COPY failed for table "events": ERROR:  invalid input syntax for type '
     'json: "PRIVATE"\nCONTEXT:  COPY events, line 7: "PRIVATE"', 1, "вид data"),
    ("pg_restore: error: could not read from input file: end of file", 1, "вид archive"),
    ('pg_restore: error: could not execute query: ERROR:  extension "vector" is not available\n'
     "Command was: PRIVATE", 1, "вид extension"),
    ('pg_restore: error: could not execute query: ERROR:  could not extend file "base/1/2": '
     "No space left on device", 3, "вид space"),
    ("Error response from daemon: container PRIVATE is not running", 3, "вид server"),
])
def test_restore_error_is_reported_by_kind_only(
    tmp_path: Path, error: str, code: int, kind: str,
) -> None:
    env = _setup(tmp_path, {"events": 1}, {"events": 1}) | {"FAKE_RESTORE_ERR": error}
    r = _run(tmp_path, env)
    office = (tmp_path / "fake" / "office").read_text(encoding="utf-8")
    assert r.returncode == code, r.stdout
    assert f"pg_restore: код 1, {kind}" in office
    assert "PRIVATE" not in r.stdout + r.stderr + office
    assert _left(tmp_path) == []


def test_tolerance_is_absolute_for_small_and_share_for_large_tables(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 100_000, "usage_log": 40},
                 {"events": 95_500, "usage_log": 25})
    assert _run(tmp_path, env, "--no-report").returncode == 0
    counts = tmp_path / "fake" / "counts" / "copy"
    counts.write_text("events 94000\nusage_log 19\n", encoding="utf-8")
    r = _run(tmp_path, env, "--no-report")
    assert r.returncode == 1
    assert "events: копия 94000, рабочая 100000, допуск 5000" in r.stdout
    assert "usage_log: копия 19, рабочая 40, допуск 20" in r.stdout


def test_empty_or_absent_table_fails_and_unread_live_is_not_verified(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 5, "usage_log": 7}, {"events": 0})
    r = _run(tmp_path, env, "--no-report")
    assert r.returncode == 1
    assert "events: в копии пусто при 5 в рабочей" in r.stdout
    assert "usage_log: в копии не читается" in r.stdout
    (tmp_path / "fake" / "counts" / "copy").write_text("events 5\nusage_log 7\n")
    (tmp_path / "fake" / "counts" / "live").write_text("events 5\n")
    r = _run(tmp_path, env, "--no-report")
    assert r.returncode == 3 and "не прочитаны usage_log" in r.stdout


def test_sha_mismatch_stops_before_restore(tmp_path: Path) -> None:
    env = _setup(tmp_path, {"events": 1, "usage_log": 1}, {"events": 1, "usage_log": 1})
    r = _run(tmp_path, env, "--no-report", "--sha256", "0" * 64)
    assert r.returncode == 2 and "sha256" in r.stdout
    assert not [c for c in _calls(tmp_path) if c.startswith("run ")]
    good = hashlib.sha256(b"PGDMP-synthetic").hexdigest().upper()
    assert _run(tmp_path, env, "--no-report", "--sha256", good).returncode == 0
