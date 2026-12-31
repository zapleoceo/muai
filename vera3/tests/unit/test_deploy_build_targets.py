"""Check that selective deployment pulls only enabled Compose services."""
from __future__ import annotations

import os
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest

VERA3 = Path(__file__).resolve().parents[2]
DEPLOY = VERA3 / "infra" / "deploy.sh"
release_images = runpy.run_path(str(VERA3 / "scripts" / "ci_release_images.py"))["release_images"]
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs Bash")


@pytest.mark.parametrize(("plan", "expected"), [
    ("", []),
    ("finance", []),
    ("dashboard\npult-worker\nfinance", [("dashboard", "dashboard"), ("pult-worker", "dashboard")]),
    ("*", [("dashboard", "dashboard"), ("gateway", "gateway"), ("pult-worker", "dashboard")]),
])
def test_only_planned_services_of_this_repository_are_pulled(plan, expected):
    build = {"dockerfile": "services/dashboard/Dockerfile"}
    config = {"services": {
        "postgres": {"image": "pgvector/pgvector:pg16"},
        "pult-worker": {"build": build}, "dashboard": {"build": build},
        "gateway": {"build": {"dockerfile": "services/gateway/Dockerfile"}},
    }}
    assert release_images(config, plan) == expected


def test_old_entrypoint_requests_all_images_without_a_base():
    script = f'source "{DEPLOY.as_posix()}"; unset VERA3_BUILD_BASE; image_plan'
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "*"


@pytest.mark.parametrize("plan", ["", "dashboard\ndispatcher\npult-worker"])
def test_start_targets_do_not_touch_dependencies_or_unrelated_services(tmp_path, plan):
    (tmp_path / "infra").mkdir()
    script = f'source "{DEPLOY.as_posix()}"\n' + """
        docker() { printf '%s\n' "$*"; }
        roll_front() { printf 'front:%s\n' "$1"; }
        front_settle() { :; }
        private_log() { echo "$TARGET_DIR/replace.log"; }
        sleep() { :; }
        start_stack "$TEST_PLAN"
        """
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30,
        env={**os.environ, "TARGET_DIR": str(tmp_path), "TEST_PLAN": plan},
    )
    assert result.returncode == 0, result.stderr
    calls = result.stdout.splitlines()
    ups = [call for call in calls if call.startswith("compose up")]
    if plan:
        assert ups == [f"compose up -d --no-deps --no-build {service}" for service in plan.splitlines()]
        assert "front:dashboard" in calls
    else:
        assert not ups
        assert not any(call.startswith("front:") for call in calls)
