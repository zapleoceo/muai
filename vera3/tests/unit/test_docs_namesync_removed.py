"""Removing a generic name must not orphan prose or a definition in another module."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/ci_gate_docs_namesync.sh"


@pytest.mark.parametrize(("name", "source", "document", "expected"), [
    ("Gate", "class Gate:\n    pass\n", "`gate.Gate` decides", 0),
    ("stops", "", "The validator stops duplicates", 0),
    ("stops", "", "`first` stops before `second`", 0),
    ("share_left", "", "Old `batch_quota.share_left` reference", 1),
    ("share_left", "", "No reference remains", 0),
])
def test_removed_names_match_code_references(tmp_path, name, source, document, expected):
    for folder in ("services", "shared", "docs"):
        (tmp_path / "vera3" / folder).mkdir(parents=True)
    (tmp_path / "vera3/shared/example.py").write_text(source)
    (tmp_path / "vera3/docs/example.md").write_text(document)
    script = SCRIPT.read_text().split("fail=0\n", 1)[1]
    result = subprocess.run(
        ["bash"], input="fail=0\n" + script, text=True, capture_output=True,
        cwd=tmp_path, env={**os.environ, "NET_ADDED": "", "NET_REMOVED": name}, check=False,
    )
    assert result.returncode == expected, result.stdout + result.stderr
