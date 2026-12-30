"""Tell a production run whether the merged pull request passed CI on its own head.

Prints `true` or `false`. Without that run, or when GitHub does not answer, the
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
from datetime import datetime
from time import monotonic, sleep
from typing import Any

WORKFLOW = ".github/workflows/deploy.yml"
#: The quick check of a pull request. A red test or browser job makes the whole run red; the full suite follows on master.
GATE_JOBS = ("docs",)  # the static gates run inside this job
PR_WAIT_SECONDS = 360
PR_POLL_SECONDS = 15
API = "https://api.github.com"
Fetch = Callable[[str], dict[str, Any]]
_SHA = re.compile(r"[0-9a-f]{40}")
_SOURCE = re.compile(r"qa-source-pr-([0-9]+)-([0-9]+)-([0-9a-f]{40})")


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL).strip()


def merged_head(head: str, before: str) -> str | None:
    """The pull request commit that this push merged into master."""
    _, *parents = _git("rev-list", "--parents", "-n1", head).split()
    return parents[1] if len(parents) == 2 and parents[0] == before else None


def _matches(run: dict[str, Any], repo: str, topic: str) -> bool:
    source = run.get("head_repository") or {}
    return (run["event"] == "pull_request"
            and run["path"] == WORKFLOW and run["head_sha"] == topic
            and source.get("full_name") == repo)


def _complete(listing: dict[str, Any], required: tuple[str, ...]) -> bool:
    """Every required job is there exactly once and green, and the listing is not cut short."""
    jobs = listing["jobs"]
    conclusions = {job["name"]: job["conclusion"] for job in jobs}
    return (listing["total_count"] == len(jobs) == len(conclusions)
            and all(conclusions.get(name) == "success" for name in required))


def _source_proof(path: str, run: dict[str, Any], pr: int, topic: str, fetch: Fetch,
                  receipts: set[str]) -> bool:
    jobs = fetch(f"{path}/jobs?per_page=100")
    if not _complete(jobs, GATE_JOBS):
        return False
    docs = next(job for job in jobs["jobs"] if job["name"] == "docs")
    # A failed-jobs rerun may reuse the earlier successful docs job and its receipt.
    docs_attempt = docs["run_attempt"]
    if not 0 < docs_attempt <= run["run_attempt"] or docs.get("head_sha") != topic:
        return False
    if run.get("pull_requests"):
        return True
    if f"qa-source-pr-{docs_attempt}-{pr}-{topic}" in receipts:
        return True
    # GitHub can relabel a reused green job with the latest run_attempt. Its
    # source receipt still belongs to the successful attempt that produced it.
    attempts = sorted({int(match[1]) for name in receipts
                       if (match := _SOURCE.fullmatch(name)) and int(match[2]) == pr
                       and match[3] == topic and 0 < int(match[1]) < docs_attempt}, reverse=True)
    for attempt in attempts:
        previous = fetch(f"{path}/attempts/{attempt}/jobs?per_page=100")
        if _complete(previous, GATE_JOBS) and any(
                job["name"] == "docs" and job.get("head_sha") == topic
                and job.get("run_attempt") == attempt for job in previous["jobs"]):
            return True
    return False


def _checked_run(repo: str, run: dict[str, Any], pr: int, topic: str, fetch: Fetch,
                 receipts: set[str]) -> bool:
    path = f"/repos/{repo}/actions/runs/{run['id']}"
    proven = _source_proof(path, run, pr, topic, fetch, receipts)
    current = fetch(path)
    return (proven and current["run_attempt"] == run["run_attempt"] and current["status"] == "completed"
            and current["conclusion"] == "success" and _matches(current, repo, topic))


def _candidate(runs: list[dict[str, Any]], repo: str, pr: int, topic: str,
               fetch: Fetch) -> tuple[dict[str, Any], set[str]] | None:
    for run in sorted(runs, key=lambda item: item["id"], reverse=True):
        if not _matches(run, repo, topic):
            continue
        if pulls := run.get("pull_requests"):
            if any(item["number"] == pr and item["base"]["ref"] == "master" for item in pulls):
                return run, set()
            continue
        listing = fetch(f"/repos/{repo}/actions/runs/{run['id']}/artifacts?per_page=100")
        receipts = {item["name"] for item in listing["artifacts"] if not item["expired"]}
        sources = {int(match[2]) for name in receipts if (match := _SOURCE.fullmatch(name)) and match[3] == topic}
        # An unproven newer run may still be this PR, so it cannot turn an older run green.
        if not sources or pr in sources:
            return run, receipts
    return None


def passed_ci(repo: str, topic: str, fetch: Fetch, *, pr: int, wait_seconds: float = 0) -> bool:
    """Only a red run stops at once: right after a merge GitHub may list the runs or their proof incompletely."""
    path = f"/repos/{repo}/actions/runs?head_sha={topic}&event=pull_request&per_page=100"
    deadline = monotonic() + wait_seconds
    while True:
        listing = fetch(path)
        runs = listing["workflow_runs"]
        candidate = _candidate(runs, repo, pr, topic, fetch) if listing["total_count"] == len(runs) else None
        if candidate is None:
            seen = f"no run of this pull request among {len(runs)} of {listing['total_count']}"
        else:
            latest, receipts = candidate
            seen = f"run {latest['id']} is {latest['conclusion'] or latest['status']}"
            if latest["conclusion"] == "success":
                if _checked_run(repo, latest, pr, topic, fetch, receipts):
                    return True
                seen += ", its proof is incomplete"
            elif latest["conclusion"] not in (None, "cancelled"):  # the run that replaced a cancelled one may be late
                print(f"pull request checks: {seen}", file=sys.stderr)
                return False
        remaining = deadline - monotonic()
        if remaining <= 0:
            print(f"pull request checks: {seen}", file=sys.stderr)
            return False
        sleep(min(PR_POLL_SECONDS, remaining))


def _fetch(path: str) -> Any:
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


def _browser_base(repo: str, head: str, fetch: Fetch) -> str | None:
    """Use a complete Chromium run on an ancestor, including across coalesced merges."""
    if not _SHA.fullmatch(head):
        return None
    candidates = []
    for workflow, count in (("deploy.yml", 8), ("browser-nightly.yml", 5)):
        path = f"/repos/{repo}/actions/workflows/{workflow}/runs?branch=master&status=success&per_page=12"
        for run in fetch(path)["workflow_runs"]:
            sha = run.get("head_sha", "")
            source = run.get("head_repository") or {}
            allowed_events = ("workflow_dispatch", "schedule") if count == 5 else ("workflow_dispatch",)
            if (run.get("path") == f".github/workflows/{workflow}" and run.get("event") in allowed_events
                    and run.get("conclusion") == "success" and run.get("head_branch") == "master"
                    and source.get("full_name") == repo and _SHA.fullmatch(sha) and _is_ancestor(sha, head)):
                candidates.append((run["id"], sha, count))
    for run_id, sha, count in sorted(candidates, reverse=True):
        required = tuple(f"console-e2e ({i})" for i in range(1, count + 1))
        jobs = fetch(f"/repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
        if _complete(jobs, required) and all(job["head_sha"] == sha for job in jobs["jobs"]
                                             if job["name"] in required):
            return sha
    return None


def _print_browser_base() -> int:
    try:
        base = _browser_base(os.environ["GITHUB_REPOSITORY"], os.environ["CI_HEAD"], _fetch)
    except (OSError, KeyError, TypeError, ValueError):
        return 1
    if not base:
        return 1
    print(base)
    return 0


def _source_number(repo: str, head: str, topic: str, deadline: float) -> int | None:
    path = f"/repos/{repo}/commits/{head}/pulls?per_page=100"
    while True:
        pulls = _fetch(path)
        numbers = {pr["number"] for pr in pulls if pr.get("merge_commit_sha") == head
                   and pr["head"]["sha"] == topic and pr["base"]["ref"] == "master"}
        remaining = deadline - monotonic()
        if numbers or remaining <= 0:
            return numbers.pop() if len(numbers) == 1 else None
        sleep(min(PR_POLL_SECONDS, remaining))


def main() -> None:
    result = False
    try:
        if os.environ.get("CI_EVENT") == "push":
            head, base = os.environ["CI_HEAD"], os.environ["CI_BEFORE"]
            topic = merged_head(head, base)
            if topic is not None:
                repo = os.environ["GITHUB_REPOSITORY"]
                deadline = monotonic() + PR_WAIT_SECONDS
                if pr := _source_number(repo, head, topic, deadline):
                    result = passed_ci(repo, topic, _fetch, pr=pr, wait_seconds=max(0, deadline - monotonic()))
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError) as exc:
        print(f"pull request checks: {type(exc).__name__}", file=sys.stderr)
    print("true" if result else "false")


if __name__ == "__main__":
    if sys.argv[1:] == ["--recovery-base"]:
        sys.exit(_print_recovery_base())
    if sys.argv[1:] == ["--browser-base"]:
        sys.exit(_print_browser_base())
    main()
