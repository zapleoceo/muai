"""Зависший тест в CI: его имя и стек в журнале, прогон кончается сразу."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest


def test_a_hung_test_names_itself_and_ends_the_run(tmp_path):
    pytest.importorskip("xdist")
    workflow = (Path(__file__).parents[3] / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
    options = re.search(r"pytest tests/ -n auto (--dist loadfile) \\\n +(--max-worker-restart=0 -o faulthandler_timeout=)\d+ (-o \S+)", workflow)
    (tmp_path / "test_hang.py").write_text(
        "import threading\ndef test_stuck():\n    threading.Event().wait()")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-n", "1", *f"{options[1]} {options[2]}3 {options[3]}".split(), str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=100,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_PLUGINS": "xdist.plugin"})
    said = done.stdout + done.stderr
    assert done.returncode == 1 and "1 failed" in said, said
    assert "crashed while running 'test_hang.py::test_stuck'" in said
    assert "in test_stuck" in said and "Timeout" in said
