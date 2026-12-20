"""Server deployments reuse images only after a verified release."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "infra" / "deploy.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")


def run_deploy(tmp_path: Path, code: str, **env: str) -> subprocess.CompletedProcess:
    (tmp_path / "infra").mkdir(exist_ok=True)
    return subprocess.run(
        ["bash", "-c", f'source "{DEPLOY.as_posix()}"; set -euo pipefail;\n{code}'],
        capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
        env={**os.environ, "TARGET_DIR": tmp_path.as_posix(),
             "CHECKOUT_DIR": tmp_path.as_posix(), "SETTLE_S": "0", **env},
    )


@pytest.mark.parametrize(("plan", "finance_active", "expected"), [
    ("*", False, "compose build --quiet"),
    ("", False, None),
    ("dashboard\ndispatcher\nfinance", False, "compose build --quiet dashboard dispatcher"),
    ("dashboard\ndispatcher\nfinance", True, "compose build --quiet dashboard dispatcher finance"),
])
def test_build_targets_respect_enabled_compose_profiles(tmp_path, plan, finance_active, expected):
    done = run_deploy(tmp_path, """
        docker() {
            if [[ "$*" == "compose config --services" ]]; then
                printf '%s\n' dashboard dispatcher
                if [[ "$TEST_FINANCE" == 1 ]]; then printf '%s\n' finance; fi
            else
                printf '%s\n' "$*"
            fi
        }
        build_and_up "$TEST_PLAN"
        """, TEST_PLAN=plan, TEST_FINANCE=str(int(finance_active)))
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert [line for line in lines if line.startswith("compose build")] == ([expected] if expected else [])
    assert "compose up -d --remove-orphans" in lines


@pytest.mark.parametrize(("previous_release", "build_ok", "healthy", "expected_code"), [
    (True, True, True, 0),
    (False, True, True, 0),
    (True, False, True, 13),
    (True, True, False, 12),
])
def test_only_healthy_complete_deployment_leaves_a_build_base(
    tmp_path, previous_release, build_ok, healthy, expected_code,
):
    state = tmp_path / "verified-state"
    if previous_release:
        state.write_bytes(b"a" * 40 + b"\n")
    done = run_deploy(tmp_path, """
        git() {
            case "$*" in
                *"rev-parse --path-format=absolute --git-path"*) printf '%s\n' "$TEST_STATE";;
                *"rev-parse HEAD"*) printf '%s\n' "$TEST_HEAD";;
                *"merge-base --is-ancestor"*) return 0;;
                *) return 99;;
            esac
        }
        python3() { printf '%s\n' dashboard dispatcher; }
        take_lock() { :; }
        sync_tree() { test ! -e "$TEST_STATE"; }
        build_and_up() {
            printf 'plan=%s\n' "$1"
            if [ "$TEST_BUILD_OK" = 0 ]; then return 13; fi
        }
        verify_nothing_missing() { :; }
        verify_containers() { :; }
        verify_gateway() { test "$TEST_HEALTHY" = 1; }
        bash() { :; }
        collect_garbage() { :; }
        main
        """, TEST_STATE=state.as_posix(), TEST_HEAD="b" * 40,
        TEST_BUILD_OK=str(int(build_ok)), TEST_HEALTHY=str(int(healthy)))
    assert done.returncode == expected_code, done.stdout + done.stderr
    expected_plan = "dashboard\ndispatcher" if previous_release else "*"
    assert f"plan={expected_plan}\n" in done.stdout
    if expected_code == 0:
        assert state.read_text(encoding="utf-8").strip() == "b" * 40
    else:
        assert not state.exists()
