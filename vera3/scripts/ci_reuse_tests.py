"""Tell a production run whether this exact tree already passed the full CI of a release branch.

Prints `true` or `false`. An incomplete answer never authorizes deployment.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

WORKFLOW = ".github/workflows/deploy.yml"
RELEASE_PREFIX = "release/"
MAX_AGE = timedelta(hours=24)  # dependencies are not pinned, so an old result proves less
UNIT_REQUIRED = ("docs", "quality", "test", *(f"test-shard ({n})" for n in range(1, 4)))
BROWSER_REQUIRED = tuple(f"console-e2e ({n})" for n in range(1, 6))
REQUIRED = UNIT_REQUIRED + BROWSER_REQUIRED
#: The docs job of a release pull request names this artifact after the tree it checked out.
TREE_ARTIFACT = "tested-tree-"
API = "https://api.github.com"
Fetch = Callable[[str], dict[str, Any]]


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL).strip()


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


def _complete(listing: dict[str, Any], *, browser: bool) -> bool:
    """Every required job is there exactly once and green, and the listing is not cut short."""
    jobs = listing["jobs"]
    if listing["total_count"] != len(jobs):
        return False
    return all([job["conclusion"] for job in jobs if job["name"] == name] == ["success"]
               for name in (REQUIRED if browser else UNIT_REQUIRED))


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
            if (_complete(fetch(f"{base}/jobs?per_page=100"), browser=browser)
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
    result = False
    try:
        event = os.environ.get("CI_EVENT")
        if event in ("push", "workflow_dispatch"):
            head = os.environ["CI_HEAD"]
            before = os.environ["CI_BEFORE"] if event == "push" else _git("rev-parse", f"{head}^1")
            topic = tested_head(head, before)
            result = topic is not None and already_tested(
                os.environ["GITHUB_REPOSITORY"], topic, _git("rev-parse", f"{head}^{{tree}}"),
                _fetch, datetime.now(UTC), browser=os.environ.get("CI_BROWSER_REQUIRED") != "false")
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError) as exc:
        print(f"full tests: {type(exc).__name__}", file=sys.stderr)
    print("true" if result else "false")


if __name__ == "__main__":
    main()
