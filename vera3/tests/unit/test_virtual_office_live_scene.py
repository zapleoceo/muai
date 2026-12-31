"""Exercise the renderer, transition trackers and courier without a browser."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("name", ["live-scene", "courier", "viewport", "zones"])
def test_scene_card_permissions_states_and_transitions(
    tmp_path: Path, name: str,
) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable; renderer checks require CI")
    project = Path(__file__).resolve().parents[2]
    scripts = Path("services/dashboard/src/dashboard/console/static/js")
    shutil.copytree(project / scripts, tmp_path / scripts)
    fixture = tmp_path / f"tests/unit/virtual-office-{name}.test.mjs"
    fixture.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).with_name(fixture.name), fixture)
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    result = subprocess.run(
        [node, "--test", str(fixture)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
