"""Tell a production run whether this exact tree already passed the full CI of a release branch.

Prints `true` or `false`. Anything unclear, including an unreachable API, prints `false`: the
release then repeats every test instead of trusting an incomplete answer.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

WORKFLOW = ".github/workflows/deploy.yml"
RELEASE_PREFIX = "release/"
MAX_AGE = timedelta(hours=24)  # dependencies are not pinned, so an old result proves less
PYTHON_JOBS = ("docs", "quality", "test", *(f"test-shard ({n})" for n in range(1, 4)))
BROWSER_JOBS = tuple(f"console-e2e ({n})" for n in range(1, 6))
REQUIRED = PYTHON_JOBS + BROWSER_JOBS
#: The docs job of a release pull request names this artifact after the tree it checked out.
TREE_ARTIFACT = "tested-tree-"
API = "https://api.github.com"
Fetch = Callable[[str], dict[str, Any]]


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], encoding="utf-8", stderr=subprocess.DEVNULL).strip()


_DASHBOARD = "vera3/services/dashboard/"
_UI = (
    _DASHBOARD + "src/dashboard/console/static/", _DASHBOARD + "src/dashboard/ui/",
    _DASHBOARD + "src/dashboard/console/pages.py", _DASHBOARD + "src/dashboard/console/routes.py",
    _DASHBOARD + "src/dashboard/console/headers.py", _DASHBOARD + "src/dashboard/render.py",
    _DASHBOARD + "src/dashboard/assets_routes.py", _DASHBOARD + "src/dashboard/auth_routes.py",
    _DASHBOARD + "src/dashboard/app.py", _DASHBOARD + "Dockerfile", _DASHBOARD + "pyproject.toml",
    "vera3/infra/nginx/", "vera3/tests/conftest.py", "vera3/tests/unit/conftest.py",
    "vera3/tests/ci_shard", WORKFLOW, "vera3/scripts/ci_install.sh",
    "vera3/scripts/ci_constraints.txt", "vera3/scripts/ci_reuse_tests.py",
)
_BROWSER_TEST = re.compile(r"\b(?:chromium|playwright|test_console_browser)\b")


def _browser_needed(base: str, head: str) -> bool:
    """Check both sides so removing or moving an interface or browser test still runs Chromium."""
    paths = _git("diff", "--name-only", "--no-renames", "-z", base, head).split("\0")
    for path in paths:
        if path.startswith(_UI) or path.startswith(_DASHBOARD) and path.endswith((".html", ".js", ".css")):
            return True
        if not path.startswith("vera3/tests/") or not path.endswith(".py"):
            continue
        for ref in (base, head):
            if _git("ls-tree", ref, "--", path) and _BROWSER_TEST.search(_git("show", f"{ref}:{path}")):
                return True
    return False


def tested_head(head: str, before: str) -> str | None:
    """The release branch commit, if merging it changed nothing it had not been tested with."""
    _, *parents = _git("rev-list", "--parents", "-n1", head).split()
    if len(parents) != 2 or parents[0] != before:
        return None
    topic = parents[1]
    if _git("rev-parse", f"{head}^{{tree}}") != _git("rev-parse", f"{topic}^{{tree}}"):
        return None
    if _git("merge-base", before, topic) != before:
        return None
    return topic


def _fresh(run: dict[str, Any], repo: str, topic: str, now: datetime) -> bool:
    source = run.get("head_repository") or {}
    finished = datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
    return (run["event"] == "pull_request" and run["conclusion"] == "success"
            and run["path"] == WORKFLOW and run["head_sha"] == topic
            and run["head_branch"].startswith(RELEASE_PREFIX)
            and source.get("full_name") == repo and now - finished <= MAX_AGE)


def _complete(listing: dict[str, Any], browser: bool) -> bool:
    """Every required job is there exactly once and green, and the listing is not cut short."""
    jobs = listing["jobs"]
    if listing["total_count"] != len(jobs):
        return False
    required = REQUIRED if browser else PYTHON_JOBS
    if not all([job["conclusion"] for job in jobs if job["name"] == name] == ["success"] for name in required):
        return False
    if browser:
        return True
    browser_results = [(job["name"], job["conclusion"]) for job in jobs
                       if job["name"] == "console-e2e" or job["name"] in BROWSER_JOBS]
    return browser_results in ([], [("console-e2e", "skipped")]) or (
        sorted(browser_results) == sorted((name, "success") for name in BROWSER_JOBS))


def _same_tree(listing: dict[str, Any], tree: str) -> bool:
    """The run recorded exactly one checked-out tree, and it is the one on master."""
    items = listing["artifacts"]
    found = [item["name"] for item in items if item["name"].startswith(TREE_ARTIFACT)]
    return listing["total_count"] == len(items) and found == [TREE_ARTIFACT + tree]


def already_tested(repo: str, topic: str, tree: str, fetch: Fetch, now: datetime, *, browser: bool = True) -> bool:
    runs = fetch(f"/repos/{repo}/actions/runs?head_sha={topic}&event=pull_request&per_page=50")
    for run in runs["workflow_runs"]:
        if _fresh(run, repo, topic, now):
            base = f"/repos/{repo}/actions/runs/{run['id']}"
            if (_complete(fetch(f"{base}/jobs?per_page=100"), browser)
                    and _same_tree(fetch(f"{base}/artifacts?per_page=100"), tree)):
                return True
    return False


def _fetch(path: str) -> dict[str, Any]:
    request = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def main() -> None:
    if len(sys.argv) == 4 and sys.argv[1] == "--browser":
        try:
            browser = _browser_needed(sys.argv[2], sys.argv[3])
        except (OSError, subprocess.CalledProcessError, UnicodeError):
            browser = True
        print("true" if browser else "false")
        return
    result = False
    try:
        if os.environ.get("CI_EVENT") == "push":
            head = os.environ["CI_HEAD"]
            before = os.environ["CI_BEFORE"]
            topic = tested_head(head, before)
            result = topic is not None and already_tested(
                os.environ["GITHUB_REPOSITORY"], topic, _git("rev-parse", f"{head}^{{tree}}"),
                _fetch, datetime.now(UTC), browser=_browser_needed(before, head))
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError) as exc:
        print(f"full tests: {type(exc).__name__}", file=sys.stderr)
    print("true" if result else "false")


if __name__ == "__main__":
    main()
