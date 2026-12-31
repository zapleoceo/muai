"""Exercise the Office renderer and real transition trackers without a browser dependency."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def test_scene_card_permissions_states_and_transitions(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable; renderer checks require CI")
    # Node 18 and newer load .js as modules inside a package with an explicit type.
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    source = Path(__file__).resolve()
    scripts = Path("services/dashboard/src/dashboard/console/static/js")
    shutil.copytree(source.parents[2] / scripts, tmp_path / scripts)
    spec = tmp_path / "tests/unit/virtual-office-live-scene.test.mjs"
    spec.parent.mkdir(parents=True)
    shutil.copyfile(source.with_name(spec.name), spec)
    result = subprocess.run(
        [node, "--test", str(spec)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
