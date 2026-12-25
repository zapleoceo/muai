"""Check that selective deployment builds only enabled Compose services."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / "infra" / "deploy.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs Bash")


@pytest.mark.parametrize(("plan", "profile", "targets"), [
    ("*", "0", ""),
    ("", "0", None),
    ("finance", "0", None),
    ("dashboard\ndispatcher\nfinance", "0", "dashboard dispatcher"),
    ("dashboard\ndispatcher\nfinance", "1", "dashboard dispatcher finance"),
])
def test_build_targets_respect_compose_profiles(tmp_path, plan, profile, targets):
    (tmp_path / "infra").mkdir()
    script = f'source "{DEPLOY.as_posix()}"\n' + """
        docker() {
            if [[ "$*" == "compose config --services" ]]; then
                printf '%s\n' dashboard dispatcher
                if [[ "$TEST_FINANCE" == 1 ]]; then printf '%s\n' finance; fi
            else
                printf '%s\n' "$*"
            fi
        }
        build_images "$TEST_PLAN"
        """
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30,
        env={
            **os.environ,
            "TARGET_DIR": tmp_path.as_posix(),
            "TEST_PLAN": plan,
            "TEST_FINANCE": profile,
        },
    )
    assert result.returncode == 0, result.stderr
    calls = result.stdout.splitlines()
    expected = [] if targets is None else [f"compose build --quiet {targets}".strip()]
    assert [call for call in calls if call.startswith("compose build")] == expected
    assert not [call for call in calls if call.startswith("compose up")]


def test_old_entrypoint_requests_full_build_without_a_base():
    script = f'source "{DEPLOY.as_posix()}"; unset VERA3_BUILD_BASE; build_plan'
    result = subprocess.run(
        ["bash", "-c", script],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "*"
