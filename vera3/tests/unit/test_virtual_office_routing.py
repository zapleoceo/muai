"""Exercise shortest legal Office corridors independently of browser geometry."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def test_shortest_corridors(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable; corridor checks require CI")
    project = Path(__file__).resolve().parents[2]
    module = Path("services/dashboard/src/dashboard/console/static/js/shell")
    target = tmp_path / module
    target.mkdir(parents=True)
    for name in ("virtual-office-routing.js", "virtual-office-geometry.js"):
        shutil.copyfile(project / module / name, target / name)
    fixture = tmp_path / "tests/unit/virtual-office-routing.test.mjs"
    fixture.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).with_name(fixture.name), fixture)
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    result = subprocess.run(
        [node, "--test", str(fixture)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
