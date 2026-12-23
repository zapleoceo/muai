"""Tell a production run whether this exact tree already passed the full CI of a release branch.

Prints `true` or `false`. Anything unclear, including an unreachable API, prints `false`: the
release then repeats every test instead of trusting an incomplete answer.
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
REQUIRED = ("docs", "quality", "test", "test-shard (", "console-e2e (")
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


def _complete(jobs: list[dict[str, Any]]) -> bool:
    for name in REQUIRED:
        found = [job["conclusion"] for job in jobs
                 if (job["name"].startswith(name) if name.endswith("(") else job["name"] == name)]
        if not found or set(found) != {"success"}:
            return False
    return True


def already_tested(repo: str, topic: str, fetch: Fetch, now: datetime) -> bool:
    runs = fetch(f"/repos/{repo}/actions/runs?head_sha={topic}&event=pull_request&per_page=50")
    for run in runs["workflow_runs"]:
        if _fresh(run, repo, topic, now):
            jobs = fetch(f"/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")
            if jobs["total_count"] <= 100 and _complete(jobs["jobs"]):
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
        if os.environ.get("CI_EVENT") == "push":
            topic = tested_head(os.environ["CI_HEAD"], os.environ["CI_BEFORE"])
            result = topic is not None and already_tested(
                os.environ["GITHUB_REPOSITORY"], topic, _fetch, datetime.now(UTC))
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError) as exc:
        print(f"full tests: {type(exc).__name__}", file=sys.stderr)
    print("true" if result else "false")


if __name__ == "__main__":
    main()
