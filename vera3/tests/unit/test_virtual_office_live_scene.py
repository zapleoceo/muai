"""Exercise the Office renderer and real transition trackers without a browser dependency."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def test_scene_card_permissions_states_and_transitions() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable; renderer checks require CI")
    result = subprocess.run(
        [node, "--experimental-default-type=module", "--test",
         str(Path(__file__).with_name("virtual-office-live-scene.test.mjs"))],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
