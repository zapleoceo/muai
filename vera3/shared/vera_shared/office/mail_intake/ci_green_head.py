"""Proof for an old standalone PR incident. Never evidence of deployment or QA."""
from __future__ import annotations

from dataclasses import dataclass

import httpx

from vera_shared.office.mail_intake import ci_github as gh
from vera_shared.office.mail_intake import ci_rules


@dataclass(frozen=True)
class Failure:
    task_id: str
    repo: str
    pr: int
    workflow: int
    run_id: int
    attempt: int
    sha: str
    jobs: tuple[str, ...]


@dataclass(frozen=True)
class Green:
    failed: Failure
    run_id: int
    attempt: int
    sha: str


def source(task_id: str, data: dict) -> Failure | None:
    """Called only for one server event with typed PR and run numbers."""
    jobs, sha, prs = data.get("jobs"), data.get("head_sha"), data.get("prs", [])
    if not (len(prs) == 1 and prs[0] > 0 and gh.REPO_NAME.fullmatch(data["repo"])
            and data.get("workflow") and min(data["workflow"], data["run_id"], data["run_attempt"]) > 0
            and isinstance(sha, str) and gh.SHA.fullmatch(sha)
            and isinstance(jobs, list) and jobs
            and all(isinstance(j, str) and j.strip() and "deploy" not in j.casefold() for j in jobs)):
        return None
    return Failure(task_id, data["repo"], prs[0], data["workflow"], data["run_id"],
                   data["run_attempt"], sha, tuple(jobs))


def _head(pull: dict, failed: Failure) -> tuple[str, str] | None:
    if (not isinstance(pull, dict) or pull.get("state") != "open" or "merged_at" not in pull
            or pull["merged_at"] is not None or pull.get("merged") is not False
            or type(pull.get("number")) is not int or pull["number"] != failed.pr):
        return None
    head, base = pull.get("head"), pull.get("base")
    for side in (head, base):
        if not isinstance(side, dict) or not isinstance(side.get("repo"), dict):
            return None
        name = side["repo"].get("full_name")
        if not isinstance(name, str) or name.casefold() != failed.repo.casefold():
            return None
    branch, sha, default = head.get("ref"), head.get("sha"), base["repo"].get("default_branch")
    if (isinstance(default, str) and default and base.get("ref") == default
            and isinstance(branch, str) and branch.strip() and branch not in ("master", "main", default)
            and isinstance(sha, str) and gh.SHA.fullmatch(sha) and sha != failed.sha):
        return branch, sha
    return None


def _matching_run(body: dict, failed: Failure, branch: str, sha: str) -> gh.RunFacts | None:
    # The generic run decoder tolerates malformed PR entries for mail routing.
    pulls = body.get("pull_requests") if isinstance(body, dict) else None
    if not (isinstance(pulls, list) and len(pulls) == 1 and isinstance(pulls[0], dict)
            and type(pulls[0].get("number")) is int and pulls[0]["number"] == failed.pr
            and isinstance(body.get("path"), str) and 0 < len(body["path"]) <= 200):
        return None
    try:
        run = gh._facts(failed.repo, body)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if (run.identity_proven and run.head_repo == failed.repo.casefold() and run.event == "pull_request"
            and run.workflow_id == failed.workflow and run.head_branch == branch
            and run.head_sha == sha and run.status == "completed"):
        return run
    return None


async def _ordinary_jobs(http: httpx.AsyncClient, failed: Failure) -> bool:
    # The event only records the first five failed jobs. Inspect the whole original attempt.
    body = await gh.get(http, f"/repos/{failed.repo}/actions/runs/{failed.run_id}/attempts/"
                              f"{failed.attempt}/jobs", {"per_page": 100})
    jobs = body.get("jobs") if isinstance(body, dict) else None
    if not (isinstance(jobs, list) and jobs and type(body.get("total_count")) is int
            and len(jobs) == body["total_count"]):
        return False
    seen: set[int] = set()
    failures = []
    for job in jobs:
        if not (isinstance(job, dict) and type(job.get("id")) is int and job["id"] > 0
                and job["id"] not in seen and type(job.get("run_id")) is int
                and type(job.get("run_attempt")) is int and job["run_id"] == failed.run_id
                and job["run_attempt"] == failed.attempt and job.get("head_sha") == failed.sha
                and isinstance(job.get("name"), str) and job["name"].strip() and job.get("conclusion")):
            return False
        seen.add(job["id"])
        if "deploy" in job["name"].casefold() and job["conclusion"] != "skipped":
            return False
        if job["conclusion"] in gh.FAILED:
            failures.append(job["name"][:120])
    return tuple(failures[:gh.MAX_JOBS]) == failed.jobs


async def verify(http: httpx.AsyncClient, failed: Failure, pull: dict) -> Green | None:
    head = _head(pull, failed)
    if not head:
        return None
    branch, sha = head
    actions = f"/repos/{failed.repo}/actions"
    old = _matching_run(await gh.get(http, f"{actions}/runs/{failed.run_id}"), failed, branch, failed.sha)
    if not (old and old.run_id == failed.run_id and old.run_attempt == failed.attempt
            and old.conclusion in gh.FAILED and old.run_number
            and ci_rules.task_id_for(old, (failed.pr,)) == failed.task_id):
        return None
    if not await _ordinary_jobs(http, failed):
        return None
    # Do not filter out a pending or red run that supersedes a successful one.
    page = await gh.get(http, f"{actions}/workflows/{failed.workflow}/runs", {"branch": branch, "per_page": 1})
    runs = page.get("workflow_runs") if isinstance(page, dict) else None
    if not (isinstance(runs, list) and len(runs) == 1
            and type(page.get("total_count")) is int and page["total_count"] > 0):
        return None
    new = _matching_run(runs[0], failed, branch, sha)
    if not (new and new.conclusion == "success"
            and new.path == old.path and new.run_id > old.run_id
            and new.run_number and new.run_number > old.run_number
            and _matching_run(await gh.get(http, f"{actions}/runs/{new.run_id}"), failed, branch, sha) == new):
        return None
    fresh = await gh.get(http, f"/repos/{failed.repo}/pulls/{failed.pr}")
    if _head(fresh, failed) != head:
        return None
    return Green(failed, new.run_id, new.run_attempt, sha)
