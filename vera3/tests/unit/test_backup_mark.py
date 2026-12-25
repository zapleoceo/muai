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
    r = _tool(_env(marks, BACKUP_MARK_NOW=str(NOW + 99)), "run", "vera", "db", "--",
              "bash", "-c", "echo partial; exit 3")
    assert r.returncode == 3 and b"partial" in r.stdout
    r = _tool(_env(marks, BACKUP_MARK_NOW=str(NOW + 99)), "run", "vera", "db", "--", "true")
    assert r.returncode == 1
    assert (marks / "vera.db.mark").read_text(encoding="utf-8") == before
    assert sorted(p.name for p in marks.iterdir()) == ["vera.db.mark"]


def test_no_mark_dir_does_not_break_copy(tmp_path: Path) -> None:
    r = _tool(_env(tmp_path / "absent"), "run", "vera", "db", "--", "cat", stdin=b"x")
    assert r.returncode == 0 and r.stdout == b"x"
    assert b"WARN" in r.stderr
    assert not (tmp_path / "absent").exists()
    assert _tool(_env(tmp_path / "absent"), "check").returncode == 0


def test_check_reports_stale_missing_and_broken(tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    copy = tmp_path / "secrets.tar.gz"
    copy.write_bytes(b"secret-archive")
    expect = "vera.db vera.secrets aibroker.db"
    env = _env(marks, BACKUP_MARK_EXPECT=expect)
    assert _tool(env, "file", "vera", "secrets", str(copy)).returncode == 0
    assert _tool(env, "run", "vera", "db", "--", "cat", stdin=b"dump").returncode == 0
    (marks / "aibroker.db.mark").write_text("# vera-backup-mark v1\nsize_bytes=x\n")

    r = _tool(env, "check")
    assert r.returncode == 1
    out = r.stdout.decode()
    assert "aibroker.db: отметка не читается" in out
    assert "vera.db" not in out and "vera.secrets" not in out

    later = _env(marks, BACKUP_MARK_EXPECT="vera.db", BACKUP_MARK_NOW=str(NOW + 26 * 3600))
    assert _tool(later, "check").returncode == 0
    stale = _env(marks, BACKUP_MARK_EXPECT="vera.db stepan2.db",
                 BACKUP_MARK_NOW=str(NOW + 27 * 3600))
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
               STATE_DIR=str(state), CAPTURE=str(sent), BACKUP_MARK_EXPECT="vera.db",
               BACKUP_MARK_TOOL=str(MARK))

    def tick(times: int = 1) -> str:
        sent.write_text("")
        for _ in range(times):
            subprocess.run(["bash", str(MONITOR), "--check-backup-freshness"], env=env,
                           capture_output=True, timeout=30, check=True)
        return sent.read_text()

    out = tick(2)
    assert out.startswith("office Резервные копии несвежие: vera.db: отметки нет")
    assert "owner" not in out
    assert _tool(env, "run", "vera", "db", "--", "cat", stdin=b"dump").returncode == 0
    out = tick(3)
    assert "office ✅ Восстановление: Отметки резервных копий снова свежие." in out
    assert "owner" not in out
