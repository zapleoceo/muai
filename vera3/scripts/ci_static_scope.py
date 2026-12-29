"""Recognize changes that need static release checks only.

Keep the allowlist narrow: executable scripts, migrations, dependency lists and
runtime assets must still exercise the affected tests.
"""
from __future__ import annotations

import subprocess
import sys

SETTINGS = {
    ".editorconfig",
    ".github/CODEOWNERS",
    ".github/dependabot.yml",
    ".ruff.toml",
    "ruff.toml",
    "pytest.ini",
    "vera3/pytest.ini",
}


def static_only(paths: list[str]) -> bool:
    """An empty or unknown diff cannot waive behavioral checks."""
    return bool(paths) and all(
        (path.startswith(("vera3/docs/", "docs/"))
            or "/" not in path and path.endswith((".md", ".rst")))
        or path.startswith("vera3/tests/")
        or path in SETTINGS
        for path in paths
    )


if __name__ == "__main__":
    changed = subprocess.check_output([
        "git", "diff", "--name-only", "--no-renames", "-z", *sys.argv[1:], "--",
    ]).decode("utf-8", errors="surrogateescape").rstrip("\0")
    print("true" if static_only(changed.split("\0") if changed else []) else "false")
