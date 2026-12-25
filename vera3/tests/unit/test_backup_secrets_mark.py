"""vera-backup.sh: отметка архива секретов; шифрование готово, но по умолчанию выключено."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
SCRIPT = SCRIPTS / "vera-backup.sh"
PROJECTS = ("aibroker", "stepan2", "vera")
ENV_FILES = ("aibroker/.env", "stepan2/infra/.env", "vera3/infra/.env")

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "win32",
    reason="нужен bash и GNU coreutils (Linux)",
)


def _run(tmp: Path, rc: int = 0, **extra: str) -> tuple[Path, Path, str]:
    dest, www, bindir, marks = tmp / "dest", tmp / "www", tmp / "bin", tmp / "marks"
    bindir.mkdir()
    marks.mkdir()
    for rel in ENV_FILES:
        f = www / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("TOKEN_SECRET=x\n", encoding="utf-8")
    docker = bindir / "docker"
    docker.write_text('#!/usr/bin/env bash\n[ "$1" = ps ] && exit 0\nexit 1\n', encoding="utf-8")
    docker.chmod(0o755)
    env = dict(os.environ, DEST=str(dest), WWW_ROOT=str(www), BACKUP_GROUP="root", TZ="UTC",
               PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}", RETAINED_REQUIRED="0",
               BACKUP_MARK_DIR=str(marks), BACKUP_MARK_TOOL=str(SCRIPTS / "vera-backup-mark.sh"))
    env.pop("SKIP_DB_PROJECTS", None)
    env.pop("SECRETS_AGE_RECIPIENTS", None)
    env.update(extra)
    r = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, encoding="utf-8",
                       env=env, timeout=60)
    assert r.returncode == rc, r.stdout + r.stderr
    return dest, marks, r.stdout


def _day(dest: Path, project: str) -> Path:
    (day,) = (dest / project / "daily").iterdir()
    return day


def test_each_secrets_archive_gets_a_mark(tmp_path: Path) -> None:
    dest, marks, _ = _run(tmp_path)
    for project in PROJECTS:
        day = _day(dest, project)
        assert {p.name for p in day.iterdir()} == {"secrets.tar.gz", "SHA256SUMS"}
        body = (marks / f"{project}.secrets.mark").read_text(encoding="utf-8")
        archive = (day / "secrets.tar.gz").read_bytes()
        assert f"sha256={hashlib.sha256(archive).hexdigest()}" in body
        assert f"size_bytes={len(archive)}" in body


def test_encryption_without_age_writes_no_plaintext_and_keeps_old_copies(
    tmp_path: Path,
) -> None:
    old = tmp_path / "dest" / "vera" / "daily" / "2020-01-01"
    old.mkdir(parents=True)
    (old / "secrets.tar.gz").write_bytes(b"old")
    os.utime(old, (0, 0))
    dest, marks, out = _run(tmp_path, rc=1,
                            SECRETS_AGE_RECIPIENTS=str(tmp_path / "no-such-recipients"))
    assert "секреты vera НЕ сохранены" in out and "ROTATION SKIPPED" in out
    assert (old / "secrets.tar.gz").read_bytes() == b"old"
    for project in PROJECTS:
        today = [d for d in (dest / project / "daily").iterdir() if d.name != "2020-01-01"]
        for day in today:
            assert not (day / "secrets.tar.gz").exists()
    assert not list(marks.iterdir())
