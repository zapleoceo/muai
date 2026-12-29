"""Tell a production run whether the merged pull request passed the full CI on its own head.

Prints `true` or `false`. Without that run, or when GitHub does not answer, the
normal production run stops before deployment. The state of master after the merge is
not compared: a release that breaks there is returned by deploy.sh.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from datetime import datetime
from typing import Any

WORKFLOW = ".github/workflows/deploy.yml"
#: Only a full run has the test-shard jobs. Its own plan decides about Chromium, and a red browser job makes the run red.
FULL_RUN_JOBS = ("docs", "quality", "test", *(f"test-shard ({n})" for n in range(1, 4)))
API = "https://api.github.com"
Fetch = Callable[[str], dict[str, Any]]
_SHA = re.compile(r"[0-9a-f]{40}")


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL).strip()


def merged_head(head: str, before: str) -> str | None:
    """The pull request commit that this push merged into master."""
    _, *parents = _git("rev-list", "--parents", "-n1", head).split()
    return parents[1] if len(parents) == 2 and parents[0] == before else None


def _green(run: dict[str, Any], repo: str, topic: str) -> bool:
    source = run.get("head_repository") or {}
    return (run["event"] == "pull_request" and run["conclusion"] == "success"
            and run["path"] == WORKFLOW and run["head_sha"] == topic
            and source.get("full_name") == repo)


def _complete(listing: dict[str, Any], required: tuple[str, ...]) -> bool:
    """Every required job is there exactly once and green, and the listing is not cut short."""
    jobs = listing["jobs"]
    conclusions = {job["name"]: job["conclusion"] for job in jobs}
    return (listing["total_count"] == len(jobs) == len(conclusions)
            and all(conclusions.get(name) == "success" for name in required))


def passed_full_ci(repo: str, topic: str, fetch: Fetch) -> bool:
    runs = fetch(f"/repos/{repo}/actions/runs?head_sha={topic}&event=pull_request&per_page=100")
    return any(_complete(fetch(f"/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100"), FULL_RUN_JOBS)
               for run in runs["workflow_runs"] if _green(run, repo, topic))


def _fetch(path: str) -> dict[str, Any]:
    request = urllib.request.Request(API + path, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def _is_ancestor(base: str, head: str) -> bool:
    try:
        _git("merge-base", "--is-ancestor", base, head)
    except subprocess.CalledProcessError:
        return False
    return True


def _recovery_base(repo: str, head: str, fetch: Fetch) -> str | None:
    """Find the latest confirmed deploy of an ancestor among recent master runs."""
    if not _SHA.fullmatch(head):
        return None
    history = fetch(f"/repos/{repo}/actions/workflows/deploy.yml/runs?branch=master&status=success&per_page=50")
    runs = history["workflow_runs"]
    if len({run["id"] for run in runs}) != len(runs):
        return None

    candidates = []
    for run in runs:
        sha = run.get("head_sha")
        source = run.get("head_repository") or {}
        if (run.get("path") == WORKFLOW and run.get("head_branch") == "master"
                and run.get("event") in ("push", "workflow_dispatch") and run.get("conclusion") == "success"
                and source.get("full_name") == repo and isinstance(sha, str) and _SHA.fullmatch(sha)):
            candidates.append((datetime.fromisoformat(run["updated_at"]), run["id"], sha))

    latest = None
    for updated, run_id, sha in sorted(candidates, reverse=True):
        # A deploy job must finish by its run's last update.
        if latest is not None and updated < latest[0]:
            break
        if not _is_ancestor(sha, head):
            continue
        jobs = fetch(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
        if not _complete(jobs, ("deploy",)):
            continue
        deploy = next(job for job in jobs["jobs"] if job["name"] == "deploy")
        if deploy.get("head_sha") != sha or not deploy.get("completed_at"):
            continue
        completed = datetime.fromisoformat(deploy["completed_at"])
        if completed <= updated and (latest is None or completed > latest[0]):
            latest = completed, sha
    return latest[1] if latest is not None else None


def _print_recovery_base() -> int:
    try:
        base = _recovery_base(os.environ["GITHUB_REPOSITORY"], os.environ["CI_HEAD"], _fetch)
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError) as exc:
        print(f"recovery base: {type(exc).__name__}", file=sys.stderr)
        return 1
    if base is None:
        print("recovery base: no confirmed ancestor deployment in recent master runs", file=sys.stderr)
        return 1
    print(base)
    return 0


def main() -> None:
    result = False
    try:
        if os.environ.get("CI_EVENT") == "push":
            topic = merged_head(os.environ["CI_HEAD"], os.environ["CI_BEFORE"])
            result = topic is not None and passed_full_ci(os.environ["GITHUB_REPOSITORY"], topic, _fetch)
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError) as exc:
        print(f"full tests: {type(exc).__name__}", file=sys.stderr)
    print("true" if result else "false")


if __name__ == "__main__":
    if sys.argv[1:] == ["--recovery-base"]:
        sys.exit(_print_recovery_base())
    main()
