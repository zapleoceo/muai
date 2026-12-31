"""vera-backup-mark.sh: отметка копии (время, размер, sha256) и тревога о несвежей в Офис."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
MARK = SCRIPTS / "vera-backup-mark.sh"
MONITOR = SCRIPTS / "vera3-monitor.sh"
NOW = 1_798_200_000

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "win32",
    reason="нужен bash и GNU coreutils (Linux)",
)


def _env(marks: Path, **extra: str) -> dict[str, str]:
    env = dict(os.environ, BACKUP_MARK_DIR=str(marks), BACKUP_MARK_NOW=str(NOW))
    env.update(extra)
    return env


def _mark(path: Path) -> dict[str, str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# vera-backup-mark v1"
    return dict(line.split("=", 1) for line in lines[1:])


def _tool(env: dict[str, str], *args: str, stdin: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(MARK), *args], input=stdin, capture_output=True, env=env, timeout=30
    )


def test_run_passes_stream_through_and_marks(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    payload = b"PGDMP" + bytes(range(256)) * 400
    r = _tool(_env(marks), "run", "vera", "db", "--", "cat", stdin=payload)
    assert r.returncode == 0, r.stderr
    assert r.stdout == payload
    got = _mark(marks / "vera.db.mark")
    assert got["project"] == "vera" and got["kind"] == "db"
    assert got["size_bytes"] == str(len(payload))
    assert got["sha256"] == hashlib.sha256(payload).hexdigest()
    assert got["finished_epoch"] == str(NOW)


def test_failed_or_empty_copy_leaves_old_mark(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    assert _tool(_env(marks), "run", "vera", "db", "--", "cat", stdin=b"old").returncode == 0
    before = (marks / "vera.db.mark").read_text(encoding="utf-8")
    later = _env(marks, BACKUP_MARK_NOW=str(NOW + 99))
    r = _tool(later, "run", "vera", "db", "--", "bash", "-c", "echo partial; exit 3")
    assert r.returncode == 3 and r.stdout == b"partial\n"
    # Пустую копию команда сочла успешной: код её, отметки нет.
    assert _tool(later, "run", "vera", "db", "--", "true").returncode == 0
    assert (marks / "vera.db.mark").read_text(encoding="utf-8") == before
    assert sorted(p.name for p in marks.iterdir()) == ["vera.db.mark"]


def test_broken_reader_is_not_marked(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    r = subprocess.run(
        ["bash", "-c", 'bash "$0" run vera db -- head -c 5000000 /dev/zero | head -c 10 >/dev/null; '
                       'exit "${PIPESTATUS[0]}"', str(MARK)],
        env=_env(marks), capture_output=True, timeout=30)
    assert r.returncode != 0
    assert not list(marks.iterdir())


@pytest.mark.parametrize("broken", ["no_dir", "bad_name", "dir_is_file", "no_counters", "no_tmp",
                                    "no_mktemp"])
def test_mark_failure_never_changes_the_copy(tmp_path: Path, broken: str) -> None:
    marks, bindir = tmp_path / "marks", tmp_path / "bin"
    bindir.mkdir()
    if broken == "dir_is_file":
        marks.write_text("x")
    elif broken != "no_dir":
        marks.mkdir()
    fakes = {"no_counters": ("sha256sum", "wc"), "no_mktemp": ("mktemp",)}.get(broken, ())
    for name in fakes:
        fake = bindir / name
        fake.write_text("#!/bin/sh\nexit 1\n", newline="\n")
        fake.chmod(0o755)
    env = _env(marks, PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}")
    if broken == "no_tmp":
        env["TMPDIR"] = str(tmp_path / "absent")
    payload = b"PGDMP" + bytes(range(256)) * 4000   # больше буфера канала
    project = "Bad Name" if broken == "bad_name" else "vera"
    r = _tool(env, "run", project, "db", "--", "cat", stdin=payload)
    assert r.returncode == 0, r.stderr
    assert r.stdout == payload
    r = _tool(env, "run", project, "db", "--", "bash", "-c", "echo part; exit 5")
    assert r.returncode == 5 and r.stdout == b"part\n"
    if marks.is_dir():
        assert bool(list(marks.iterdir())) == (broken == "no_tmp")


def test_nothing_is_on_until_expect_list_is_written(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    assert _tool(_env(marks), "check").returncode == 0
    marks.mkdir()
    r = _tool(_env(marks), "check")
    assert r.returncode == 0 and r.stdout == b""
    (marks / "expect").write_text("\n", newline="\n")
    assert _tool(_env(marks), "check").returncode == 1


def test_check_reports_stale_missing_and_broken(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    copy = tmp_path / "secrets.tar.gz"
    copy.write_bytes(b"secret-archive")
    expect = marks / "expect"
    expect.write_text("vera.db vera.secrets\naibroker.db\n", newline="\n")
    env = _env(marks)
    assert _tool(env, "file", "vera", "secrets", str(copy)).returncode == 0
    assert _tool(env, "run", "vera", "db", "--", "cat", stdin=b"dump").returncode == 0
    (marks / "aibroker.db.mark").write_text("# vera-backup-mark v1\nsize_bytes=x\n")

    r = _tool(env, "check")
    assert r.returncode == 1
    out = r.stdout.decode()
    assert "aibroker.db: отметка не читается" in out
    assert "vera.db" not in out and "vera.secrets" not in out

    expect.write_text("vera.db\n", newline="\n")
    later = _env(marks, BACKUP_MARK_NOW=str(NOW + 26 * 3600))
    assert _tool(later, "check").returncode == 0
    expect.write_text("vera.db stepan2.db\n", newline="\n")
    stale = _env(marks, BACKUP_MARK_NOW=str(NOW + 27 * 3600))
    out = _tool(stale, "check").stdout.decode()
    assert "vera.db: последней копии 27 ч (порог 26 ч)" in out
    assert "stepan2.db: отметки нет" in out


def test_monitor_sends_stale_backup_to_office(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sent = tmp_path / "sent"
    env_file = tmp_path / "env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=synthetic\nOWNER_TELEGRAM_ID=0\n")
    for name, body in {
        "docker": 'case "$*" in *monitor_notice*) printf "office %s\\n" "${@: -1}" >> "$CAPTURE";; esac',
        "logger": "exit 0",
        "curl": 'printf "owner %s\\n" "$*" >> "$CAPTURE"; echo \'{"ok":true}\'',
    }.items():
        fake = bindir / name
        fake.write_text("#!/bin/bash\n" + body + "\n")
        fake.chmod(0o700)
    env = _env(marks, PATH=f"{bindir}:/usr/bin:/bin", ENV_FILE=str(env_file),
               STATE_DIR=str(state), CAPTURE=str(sent),
               BACKUP_MARK_TOOL=str(MARK))

    def tick(times: int = 1) -> str:
        sent.write_text("")
        for _ in range(times):
            subprocess.run(["bash", str(MONITOR), "--check-backup-freshness"], env=env,
                           capture_output=True, timeout=30, check=True)
        return sent.read_text()

    assert tick(2) == ""   # каталог есть, список не записан: монитор молчит
    (marks / "expect").write_text("vera.db\n", newline="\n")
    out = tick(2)
    assert out.startswith("office Резервные копии несвежие: vera.db: отметки нет")
    assert "owner" not in out
    assert _tool(env, "run", "vera", "db", "--", "cat", stdin=b"dump").returncode == 0
    out = tick(3)
    assert "office ✅ Восстановление: Отметки резервных копий снова свежие." in out
    assert "owner" not in out


def test_local_sniffer_dump_does_not_hide_stale_nas(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    (marks / "expect").write_text("sniffer.db\n")
    env = _env(marks, SNIFFER_LOCAL_DUMP_DIR=str(tmp_path))
    assert _tool(env, "run", "sniffer", "db", "--", "cat", stdin=b"first").returncode == 0
    later = NOW + 27 * 3600
    env["BACKUP_MARK_NOW"] = str(later)
    dump = tmp_path / "sniffer-20261226-0000.dump"
    dump.write_bytes(b"local")
    os.utime(dump, (later, later))
    for _ in range(2):
        stale = _tool(env, "check")
        assert stale.returncode == 1
        assert "поток NAS" in stale.stdout.decode() and "файл PostgreSQL от" in stale.stdout.decode()
    assert _tool(env, "run", "sniffer", "db", "--", "cat", stdin=b"new").returncode == 0
    assert _tool(env, "check").returncode == 0
