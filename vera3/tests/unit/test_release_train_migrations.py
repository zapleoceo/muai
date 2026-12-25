"""release_train.sh говорит, что выкладка сделает с новыми миграциями пакета."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release_train.sh"
FOLDER = "vera3/infra/migrations"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-c", "user.email=ci@example.test", "-c", "user.name=CI", *args],
                                   cwd=repo, text=True, stderr=subprocess.DEVNULL).strip()


def _train(tmp_path: Path, files: dict[str, str]) -> subprocess.CompletedProcess[str]:
    origin, work, bindir = tmp_path / "origin", tmp_path / "work", tmp_path / "bin"
    (origin / FOLDER).mkdir(parents=True)
    bindir.mkdir()
    _git(origin, "init", "-q", "-b", "master")
    _git(origin, "commit", "--allow-empty", "-qm", "base")
    _git(origin, "switch", "-qc", "topic")
    for name, sql in files.items():
        (origin / FOLDER / f"{name}.sql").write_bytes(f"{sql}\n".encode())
    _git(origin, "add", "--all")
    _git(origin, "commit", "-qm", "topic")
    sha = _git(origin, "rev-parse", "HEAD")
    _git(tmp_path, "clone", "-q", "-b", "master", str(origin), str(work))
    (bindir / "gh").write_bytes(
        f'#!/bin/bash\ncase "$*" in *reviews*) echo "PASS 2026-12-25 VERDICT: PASS" ;; *) echo {sha} ;; esac\n'.encode())
    (bindir / "gh").chmod(0o755)
    names = {f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
             for key, value in (("NAME", "CI"), ("EMAIL", "ci@example.test"))}
    return subprocess.run(["bash", str(SCRIPT), f"7:{sha}"], cwd=work, capture_output=True, text=True,
                          encoding="utf-8", timeout=60, env={
                              **os.environ, **names, "PYTHON": Path(sys.executable).as_posix(), "TRAIN_DRY_RUN": "1", "TODAY": "2026-12-25",
                              "PATH": f"{bindir.as_posix()}{os.pathsep}{os.environ['PATH']}"})


def test_batch_names_applied_and_deferred_migrations(tmp_path):
    done = _train(tmp_path, {"200_add": "SELECT 1;", "201_later": "-- deferred-until: 2026-12-31\nSELECT 1;"})
    assert done.returncode == 0, done.stdout + done.stderr
    auto, deferred = done.stdout.split("Отложенные миграции")
    assert "выкладка накатит сама" in auto
    assert "200_add" in auto
    assert "201_later" not in auto
    assert "201_later" in deferred


def test_unmarked_removal_stops_the_batch(tmp_path):
    done = _train(tmp_path, {"200_drop": "DROP TABLE a;"})
    assert done.returncode == 1
    assert "200_drop" in done.stdout
    assert "destructive-ok" in done.stdout
