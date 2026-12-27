"""scripts/preflight.sh: режимы гейт / partial и коды возврата.

Скрипт гоняется в одноразовом git-репозитории с локальным «origin»; python
подменён заглушкой, поэтому проверяется логика скрипта, а не сам pytest/ruff.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="нужен bash")

STUB_PY = """#!/usr/bin/env bash
# Заглушка python: STUB_MISSING — список через запятую: pytest_cov, diff_cover, ruff.
case "$1" in
  -c) [[ ",${STUB_MISSING:-}," == *,pytest_cov,* ]] && exit 1; exit 0 ;;
  -m)
    case "$2" in
      diff_cover.diff_cover_tool) [[ ",${STUB_MISSING:-}," == *,diff_cover,* ]] && exit 1; exit 0 ;;
      pip) [[ ",${STUB_MISSING:-}," == *,ruff,* ]] && exit 1
        while [ "$1" != --target ]; do shift; done
        mkdir -p "$2/bin"; printf '#!/bin/sh\nexit "${STUB_RUFF_CODE:-0}"\n' > "$2/bin/ruff"; chmod +x "$2/bin/ruff"; exit 0 ;;
      pytest) for a in "$@"; do [[ "$a" == --cov-report=xml:* ]] && : > coverage.xml; done; exit 0 ;;
      *) exit 0 ;;
    esac ;;
  *) exit 0 ;;
esac
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
        cwd=cwd, check=True, capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(origin))
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-b", "master")
    dest = work / "vera3" / "scripts"
    dest.mkdir(parents=True)
    for name in ["preflight.sh", "ci_install.sh", *[p.name for p in SCRIPTS.glob("ci_gate_*.sh")]]:
        shutil.copy(SCRIPTS / name, dest / name)
    (work / "vera3" / "docs").mkdir()
    (work / "vera3" / "docs" / "a.md").write_text("a\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "base")
    _git(work, "push", "-q", "origin", "master")
    _git(work, "checkout", "-q", "-b", "feat")
    (work / "vera3" / "docs" / "b.md").write_text("b\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "change")
    return work


@pytest.fixture
def stub_py(tmp_path: Path) -> Path:
    p = tmp_path / "stubpy"
    p.write_text(STUB_PY, encoding="utf-8", newline="\n")
    p.chmod(0o755)
    return p


def _run(repo: Path, stub: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    full = {**os.environ, "PREFLIGHT_PY": stub.as_posix(), "XDG_CACHE_HOME": (stub.parent / "cache").as_posix(), **env}
    for k in ("PREFLIGHT_PG_URL", "STUB_MISSING"):
        if k not in env:
            full.pop(k, None)
    return subprocess.run(
        [BASH, "vera3/scripts/preflight.sh", *args],
        cwd=repo, env=full, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )


PG = {"PREFLIGHT_PG_URL": "postgresql+asyncpg://u:p@localhost/db"}


def test_full_set_passing_gives_pass(repo: Path, stub_py: Path) -> None:
    r = _run(repo, stub_py, **PG)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "RESULT: PASS" in r.stdout


def test_fetch_failure_is_blocker(repo: Path, stub_py: Path) -> None:
    _git(repo, "remote", "set-url", "origin", str(repo / "no-such-remote"))
    r = _run(repo, stub_py, **PG)
    assert r.returncode != 0
    assert "stale base: fetch failed" in r.stdout
    assert "RESULT: PASS" not in r.stdout


def test_missing_pg_url_is_incomplete(repo: Path, stub_py: Path) -> None:
    r = _run(repo, stub_py)
    assert r.returncode == 3, r.stdout
    assert "RESULT: INCOMPLETE" in r.stdout
    assert "PREFLIGHT_PG_URL" in r.stdout


@pytest.mark.parametrize("tool", ["pytest_cov", "diff_cover"])
def test_missing_dependency_is_incomplete(repo: Path, stub_py: Path, tool: str) -> None:
    r = _run(repo, stub_py, STUB_MISSING=tool, **PG)
    assert r.returncode == 3, r.stdout
    assert "RESULT: INCOMPLETE" in r.stdout
    assert "RESULT: PASS" not in r.stdout


def test_partial_never_prints_pass(repo: Path, stub_py: Path) -> None:
    r = _run(repo, stub_py, "--partial", **PG)
    assert r.returncode == 0, r.stdout
    assert "RESULT: PARTIAL" in r.stdout
    assert "non-gating" in r.stdout
    assert "RESULT: PASS" not in r.stdout


def test_partial_without_pg_states_ci_authoritative(repo: Path, stub_py: Path) -> None:
    r = _run(repo, stub_py, "--partial")
    assert r.returncode == 0, r.stdout
    assert "PG integration: not run — CI authoritative" in r.stdout
    assert "RESULT: PASS" not in r.stdout


def test_fast_implies_partial(repo: Path, stub_py: Path) -> None:
    r = _run(repo, stub_py, "--fast")
    assert "RESULT: PARTIAL" in r.stdout
    assert "RESULT: PASS" not in r.stdout


def test_quick_runs_the_gates_without_pytest(repo: Path, stub_py: Path) -> None:
    done = _run(repo, stub_py, "--quick")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "RESULT: QUICK" in done.stdout
    assert "=== pytest" not in done.stdout


@pytest.mark.parametrize("documented", [True, False])
def test_quick_requires_behavioral_docs_not_internal_symbol_names(repo: Path, stub_py: Path, documented: bool) -> None:
    code = repo / "vera3" / "shared" / "pkg"
    code.mkdir(parents=True)
    (code / "new.py").write_text("class Backoff:\n    pass\n")
    if not documented:
        (repo / "vera3" / "docs" / "b.md").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "symbol")
    done = _run(repo, stub_py, "--quick")
    assert "'Backoff' not mentioned" not in done.stdout
    if documented:
        assert done.returncode == 0, done.stdout + done.stderr
        assert "docs gate passed" in done.stdout
        assert "RESULT: QUICK" in done.stdout
    else:
        assert done.returncode == 1, done.stdout + done.stderr
        assert "vera3/docs was not updated" in done.stdout
        assert "RESULT: FAIL" in done.stdout


def test_ruff_of_the_ci_version_comes_from_the_cache(repo: Path, stub_py: Path) -> None:
    module = repo / "vera3" / "shared" / "module.py"
    module.parent.mkdir()
    module.write_text("import os\n")
    (repo / "vera3" / "docs" / "b.md").write_text("module\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "module")
    assert _run(repo, stub_py, "--quick").returncode == 0
    again = _run(repo, stub_py, "--quick", STUB_MISSING="ruff", STUB_RUFF_CODE="1")
    assert again.returncode == 1, "второй запуск берёт ruff из кэша, без установки"
    version = next(line for line in (SCRIPTS / "ci_install.sh").read_text(encoding="utf-8").splitlines()
                   if line.startswith("RUFF=")).split("==")[1].strip('"')
    assert [p.name for p in (stub_py.parent / "cache" / "vera-ci").glob(f"ruff-{version}_*")]


@pytest.mark.parametrize(("folder", "spare", "code"), [
    ("services", 0, 0), ("services", 1, 1), ("shared", 12, 0), ("shared", 13, 1),
])
def test_long_import_fails_without_ruff(repo: Path, stub_py: Path, folder: str, spare: int, code: int) -> None:
    line = "from package import "
    line += "n" * (88 + spare - len(line))
    module = repo / "vera3" / folder / "module.py"
    module.parent.mkdir()
    module.write_text(f"{line}\n", encoding="utf-8", newline="\n")
    (repo / "vera3" / "docs" / "b.md").write_text("module\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "module")
    r = _run(repo, stub_py, "--quick", STUB_MISSING="ruff")
    assert r.returncode == code, r.stdout + r.stderr
    assert ("module.py:1:" in r.stdout) is bool(code)


@pytest.mark.parametrize("tail", [0, 20_000], ids=["one_line", "large_file"])
def test_a_secret_in_an_added_line_is_found_and_not_printed(repo: Path, tail: int) -> None:
    token = "ghp" + "_" + "a1B2" * 9
    (repo / "vera3" / "docs" / "c.md").write_text(f"key = {token}\n" + "строка\n" * tail, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "leak")

    def scan(base: str, head: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(BASH), "vera3/scripts/ci_gate_secrets.sh", base, head], cwd=repo,
                              capture_output=True, text=True, encoding="utf-8", timeout=60)

    found = scan("HEAD~1", "HEAD")
    assert found.returncode == 1, found.stdout
    assert token not in found.stdout
    assert scan("HEAD", "HEAD~1").returncode == 0  # строка удалена, а не добавлена
