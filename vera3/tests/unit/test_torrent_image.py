from __future__ import annotations

import ast
import importlib.util
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[2] / "services/torrent-search"


def test_image_declares_every_direct_runtime_dependency() -> None:
    local = {path.stem for path in (SERVICE / "src").glob("*.py")}
    imports: set[str] = set()
    for path in [*sorted((SERVICE / "src").glob("*.py")), SERVICE / "smoke.py"]:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                imports.add(node.module.split(".")[0])
    third_party = imports - local - sys.stdlib_module_names
    installed = set()
    for line in (SERVICE / "Dockerfile").read_text().splitlines():
        if line.startswith("RUN pip install "):
            installed.update(token.split("==")[0] for token in shlex.split(line))
    distributions = {"torrent_search": "torrent-search-mcp"}
    missing = {distributions.get(name, name) for name in third_party} - installed
    assert not missing, f"Undeclared image dependencies: {sorted(missing)}"


def test_packaged_server_smoke() -> None:
    missing = [name for name in ("fastmcp", "torrent_search")
               if importlib.util.find_spec(name) is None]
    if missing:
        pytest.skip(f"Image smoke needs installed packages: {', '.join(missing)}")
    environment = {**os.environ, "PYTHONPATH": str(SERVICE / "src")}
    result = subprocess.run(
        [sys.executable, "-B", str(SERVICE / "smoke.py")],
        env=environment, capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
