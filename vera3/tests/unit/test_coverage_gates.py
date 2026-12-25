"""Пороги покрытия: новые строки (ci_gate_diffcover.sh) и пакет (check_coverage.py)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

coverage = pytest.importorskip("coverage")
pytest.importorskip("diff_cover")

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BASH = shutil.which("bash")

DASHBOARD = "vera3/services/dashboard/src/dashboard/a.py"
SHARED = "vera3/shared/vera_shared/b.py"
NEW_CODE = "\n\ndef added() -> int:\n    one = 1\n    two = 2\n    return one + two\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.mark.skipif(BASH is None, reason="нужен bash")
@pytest.mark.parametrize(("executed", "code"), [([1, 4], 1), ([1, 4, 5, 6, 7], 0)],
                         ids=["without_test", "with_test"])
def test_new_dashboard_code_needs_a_test(tmp_path: Path, executed: list[int], code: int) -> None:
    (tmp_path / "vera3" / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPTS / "ci_gate_diffcover.sh", tmp_path / "vera3" / "scripts")
    for name in (DASHBOARD, SHARED):
        (tmp_path / name).parent.mkdir(parents=True)
        (tmp_path / name).write_text("X = 1\n", newline="\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / DASHBOARD).write_text("X = 1\n" + NEW_CODE, newline="\n")
    _git(tmp_path, "commit", "-q", "-am", "new code")
    data = coverage.CoverageData(str(tmp_path / "vera3" / ".coverage"))
    data.add_lines({str(tmp_path / DASHBOARD): executed, str(tmp_path / SHARED): [1]})
    data.write()

    env = {k: v for k, v in os.environ.items() if not k.startswith(("COV_", "COVERAGE_"))}
    env["PY"] = Path(sys.executable).as_posix()
    done = subprocess.run([BASH, "vera3/scripts/ci_gate_diffcover.sh", base], cwd=tmp_path,
                          env=env, capture_output=True, encoding="utf-8", errors="replace")

    assert done.returncode == code, done.stdout + done.stderr


@pytest.mark.parametrize(("dashboard_hits", "code"), [(90, 1), (93, 0)])
def test_dashboard_package_floor(tmp_path: Path, dashboard_hits: int, code: int) -> None:
    sys.path.insert(0, str(SCRIPTS))
    try:
        import check_coverage
    finally:
        sys.path.remove(str(SCRIPTS))
    classes = []
    for pkg in check_coverage.FLOORS:
        name = "shared/vera_shared/a.py" if pkg == "vera_shared" else f"services/{pkg}/a.py"
        hits = dashboard_hits if pkg == "dashboard" else 100
        lines = "".join(f'<line hits="{int(i < hits)}"/>' for i in range(100))
        classes.append(f'<class filename="{name}">{lines}</class>')
    report = tmp_path / "coverage.xml"
    report.write_text(f"<coverage>{''.join(classes)}</coverage>")

    assert check_coverage.main(["check_coverage", str(report)]) == code
