"""Полный список инструментов коннектора `vera/github`, собранный по темам."""
from __future__ import annotations

from vera_hub import (
    github_ci_tools,
    github_commit_tools,
    github_issue_tools,
    github_pr_tools,
    github_repo_tools,
)

_ALL = (*github_repo_tools.TOOLS, *github_commit_tools.TOOLS, *github_pr_tools.TOOLS,
        *github_issue_tools.TOOLS, *github_ci_tools.TOOLS)
READ_TOOLS = tuple(t for t in _ALL if not t.write)
WRITE_TOOLS = tuple(t for t in _ALL if t.write)
ALL_TOOLS = READ_TOOLS + WRITE_TOOLS
