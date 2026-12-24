"""vera-backup.sh: дампы БД vera/aibroker/stepan2 перенесены в NAS-поток, секреты остаются."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "vera-backup.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "win32",
    reason="нужен bash и GNU coreutils (Linux)",
)

CONTAINERS = ("aibroker-postgres", "stepan2-postgres", "vera3-postgres")
ENV_FILES = ("aibroker/.env", "stepan2/infra/.env", "vera3/infra/.env")
# Скрипт читает часы дважды (`date +%F` и `date +%u`), тест — третий раз для FULL_DOW.
# Прогон через полночь давал разные дни, и weekly не создавался. Часы скрипта закреплены.
FIXED = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)  # воскресенье, середина дня
REAL_DATE = shutil.which("date")


def _setup(tmp: Path) -> tuple[Path, Path, Path]:
    dest, www, bindir = tmp / "dest", tmp / "www", tmp / "bin"
    bindir.mkdir()
    for rel in ENV_FILES:
        f = www / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("TOKEN_SECRET=x\n", encoding="utf-8")
    docker = bindir / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = ps ]; then printf "%s\n" '
        + " ".join(CONTAINERS)
        + "; exit ${FAKE_PS_RC:-0}; fi\n"
        'echo "fake-pg_dump $*"\n',
        encoding="utf-8",
    )
    docker.chmod(0o755)
    date = bindir / "date"
    date.write_text(
        f'#!/usr/bin/env bash\nexec "{REAL_DATE}" -d "@{int(FIXED.timestamp())}" "$@"\n',
        encoding="utf-8",
    )
    date.chmod(0o755)
    return dest, www, bindir


def _run(tmp: Path, rc: int = 0, **extra: str) -> tuple[Path, str]:
    dest, www, bindir = _setup(tmp)
    env = dict(
        os.environ,
        DEST=str(dest),
        WWW_ROOT=str(www),
        PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
        BACKUP_GROUP="root",
        TZ="UTC",
        FULL_DOW=str(FIXED.isoweekday()),  # weekly в закреплённый день
    )
    env.pop("SKIP_DB_PROJECTS", None)
    env.update(extra)
    r = subprocess.run(
        ["bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
    )
    assert r.returncode == rc, r.stderr
    return dest, r.stdout


def _names(d: Path) -> set[str]:
    return {p.name for p in d.iterdir()} if d.is_dir() else set()


def _today(dest: Path, project: str) -> Path:
    (day,) = (dest / project / "daily").iterdir()
    return day


def test_default_skips_all_dbs_keeps_secrets(tmp_path: Path) -> None:
    dest, out = _run(tmp_path)
    for project in ("vera", "aibroker", "stepan2"):
        assert _names(_today(dest, project)) == {"secrets.tar.gz", "SHA256SUMS"}
        assert (
            f"db dump of {project} skipped (SKIP_DB_PROJECTS; DB goes to NAS stream)"
            in out
        )
    assert not (dest / "vera" / "weekly").exists()


def test_empty_skip_list_restores_all_dumps_and_weekly(tmp_path: Path) -> None:
    dest, out = _run(tmp_path, SKIP_DB_PROJECTS="")
    for project in ("aibroker", "stepan2"):
        assert _names(_today(dest, project)) == {
            f"{project}.dump",
            "secrets.tar.gz",
            "SHA256SUMS",
        }
    assert _names(_today(dest, "vera")) == {"vera.dump", "secrets.tar.gz", "SHA256SUMS"}
    (week,) = (dest / "vera" / "weekly").iterdir()
    assert _names(week) == {"vera.dump", "SHA256SUMS"}
    assert "skipped" not in out


def test_skip_list_accepts_comma_and_spaces(tmp_path: Path) -> None:
    dest, _ = _run(tmp_path, SKIP_DB_PROJECTS="vera, stepan2")
    assert _names(_today(dest, "vera")) == {"secrets.tar.gz", "SHA256SUMS"}
    assert _names(_today(dest, "stepan2")) == {"secrets.tar.gz", "SHA256SUMS"}
    assert _names(_today(dest, "aibroker")) == {
        "aibroker.dump",
        "secrets.tar.gz",
        "SHA256SUMS",
    }


def test_docker_failure_is_an_error_keeps_secrets_and_old_copies(tmp_path: Path) -> None:
    old = tmp_path / "dest" / "vera" / "daily" / "2020-01-01"
    old.mkdir(parents=True)
    os.utime(old, (0, 0))
    dest, out = _run(tmp_path, rc=1, SKIP_DB_PROJECTS="", FAKE_PS_RC="1", RETAINED_REQUIRED="0")
    assert "docker ps failed" in out and "ROTATION SKIPPED" in out
    assert old.is_dir()
    (today,) = (dest / "aibroker" / "daily").iterdir()
    assert _names(today) == {"secrets.tar.gz", "SHA256SUMS"}
