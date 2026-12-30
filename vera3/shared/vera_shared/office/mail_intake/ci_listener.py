"""A green Listener test run on master proves CI recovery only, never a device installation."""
from __future__ import annotations

import httpx

from vera_shared.office.mail_intake import ci_attempts
from vera_shared.office.mail_intake import ci_github as gh
from vera_shared.office.mail_intake.ci_green_head import Failure, Green

REPO = "zapleoceo/muai"
WORKFLOW = 341783239
PATH = ".github/workflows/listener-tests.yml"
STEPS = {"test": {"Install test deps", "Pytest", "Ruff"}, "windows-tray": {"Install test deps", "Pytest"}}


def _matches(run: gh.RunFacts) -> bool:
    return (run.identity_proven and run.provider_repo == run.head_repo == REPO
            and run.workflow_id == WORKFLOW and run.path == PATH and run.event == "push"
            and run.head_branch == "master" and run.status == "completed")


async def _jobs(http: httpx.AsyncClient, run: gh.RunFacts, failed: tuple[str, ...]) -> bool:
    body = await gh.get(http, f"/repos/{REPO}/actions/runs/{run.run_id}/attempts/{run.run_attempt}/jobs",
                        {"per_page": 100})
    jobs = body["jobs"]
    if body["total_count"] != len(jobs) or len(jobs) != len(STEPS) or {j["name"] for j in jobs} != set(STEPS):
        return False
    for job in jobs:
        if (job["run_id"], job["run_attempt"], job["head_sha"]) != (run.run_id, run.run_attempt, run.head_sha):
            return False
        if job["name"] in failed:
            if job["conclusion"] != "failure":
                return False
            continue
        if job["conclusion"] != "success":
            return False
        for name in STEPS[job["name"]]:
            if [s["conclusion"] for s in job["steps"] if s["name"] == name] != ["success"]:
                return False
    return True


async def verify(http: httpx.AsyncClient, failure: Failure, pull: dict) -> Green | None:
    """Require the exact failed push, a later successful descendant and no untested Listener changes."""
    base = pull["base"]
    if not (failure.repo == REPO and failure.workflow == WORKFLOW and set(failure.jobs) <= set(STEPS)
            and pull["number"] == failure.pr and pull["merged"] is True
            and pull["merge_commit_sha"] == failure.sha and base["repo"]["full_name"] == REPO
            and base["ref"] == base["repo"]["default_branch"] == "master"):
        return None
    old = await gh.fetch_run(http, REPO, failure.run_id)
    if not (_matches(old) and old.run_attempt == failure.attempt and old.head_sha == failure.sha
            and old.conclusion == "failure" and await _jobs(http, old, failure.jobs)):
        return None
    run = await ci_attempts.latest_deploy(http, REPO, WORKFLOW, "master", [(failure.run_id, failure.attempt)])
    if not run:
        return None
    new = gh._facts(REPO, run)
    if not (_matches(new) and new.run_id > old.run_id and await _jobs(http, new, ())):
        return None
    compare = f"/repos/{REPO}/compare/"
    fix = await gh.get(http, f"{compare}{old.head_sha}...{new.head_sha}")
    tip = await gh.get(http, f"{compare}{new.head_sha}...master")
    if fix["status"] != "ahead" or tip["status"] not in ("identical", "ahead"):
        return None
    for diff in (fix, tip):
        files = diff["files"]
        if not isinstance(files, list) or len(files) >= 300:
            return None
        for item in files:
            for path in (item["filename"], item.get("previous_filename", "")):
                if path == PATH or (diff is tip and path.startswith("vera-listener/")):
                    return None
    if new != await gh.latest_on_branch(http, old, completed=False):
        return None
    return Green(failure, new.run_id, new.run_attempt, new.head_sha)
