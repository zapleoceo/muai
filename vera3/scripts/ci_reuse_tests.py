"""Tell a production run whether this exact tree already passed the required premerge CI.

Prints `true` or `false`. If the proof is missing or cannot be verified, the
normal production run stops before deployment.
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
CORE_JOBS = ("docs", "quality", "test", *(f"test-shard ({n})" for n in range(1, 4)))
REQUIRED = (*CORE_JOBS, *(f"console-e2e ({n})" for n in range(1, 6)))
#: The full pull-request docs job records the checked-out tree and browser profile.
TREE_ARTIFACT = "tested-tree-"
API = "https://api.github.com"
Fetch = Callable[[str], dict[str, Any]]
_SHA = re.compile(r"[0-9a-f]{40}")


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL).strip()


def tested_head(head: str, before: str) -> str | None:
    """The topic commit, if merging it left its tested tree intact."""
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
            and source.get("full_name") == repo and timedelta(0) <= now - finished <= MAX_AGE)


def _complete(listing: dict[str, Any], required: tuple[str, ...]) -> bool:
    """Every required job is there exactly once and green, and the listing is not cut short."""
    jobs = listing["jobs"]
    conclusions = {job["name"]: job["conclusion"] for job in jobs}
    return (listing["total_count"] == len(jobs) == len(conclusions)
            and all(conclusions.get(name) == "success" for name in required))


def _profile(listing: dict[str, Any], tree: str) -> str | None:
    """Read the unique artifact for the exact tree and recognize its test profile."""
    items = listing["artifacts"]
    names = {item["name"] for item in items}
    found = [item for item in items if item["name"].startswith(TREE_ARTIFACT)]
    if listing["total_count"] != len(items) or len(names) != len(items) or len(found) != 1:
        return None
    artifact = found[0]
    if artifact.get("expired"):
        return None
    prefix = TREE_ARTIFACT + tree
    if re.fullmatch(re.escape(prefix) + r"-affected-[0-9a-f]{64}", artifact["name"]):
        return artifact["name"].removeprefix(prefix + "-")
    return {prefix: "legacy", f"{prefix}-browser": "browser", f"{prefix}-no-browser": "no-browser"}.get(
        artifact["name"])


def already_tested(
    repo: str, topic: str, tree: str, fetch: Fetch, now: datetime, *, browser_required: bool = True, browser_profile: str | None = None,
) -> bool:
    runs = fetch(f"/repos/{repo}/actions/runs?head_sha={topic}&event=pull_request&per_page=50")
    listed = runs["workflow_runs"]
    if runs["total_count"] != len(listed) or len({run["id"] for run in listed}) != len(listed):
        return False
    for run in listed:
        if not _fresh(run, repo, topic, now):
            continue
        base = f"/repos/{repo}/actions/runs/{run['id']}"
        profile = _profile(fetch(f"{base}/artifacts?per_page=100"), tree)
        if profile is None or (profile == "no-browser" and browser_required):
            continue
        if profile == "legacy" and not (run.get("head_branch") or "").startswith(RELEASE_PREFIX):
            continue
        if profile.startswith("affected-"):
            if profile != browser_profile or not browser_required or run.get("run_attempt") != 1:
                continue
            required = (*CORE_JOBS, "console-e2e (1)")
        else:
            required = CORE_JOBS if profile == "no-browser" else REQUIRED
        if _complete(fetch(f"{base}/jobs?per_page=100"), required):
            return True
    return False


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
            head = os.environ["CI_HEAD"]
            topic = tested_head(head, os.environ["CI_BEFORE"])
            result = topic is not None and already_tested(
                os.environ["GITHUB_REPOSITORY"], topic, _git("rev-parse", f"{head}^{{tree}}"),
                _fetch, datetime.now(UTC), browser_required=os.environ.get("CI_BROWSER_REQUIRED") != "false",
                browser_profile=os.environ.get("CI_BROWSER_PROFILE"))
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError) as exc:
        print(f"full tests: {type(exc).__name__}", file=sys.stderr)
    print("true" if result else "false")


if __name__ == "__main__":
    if sys.argv[1:] == ["--recovery-base"]:
        sys.exit(_print_recovery_base())
    main()
