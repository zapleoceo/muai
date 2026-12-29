"""Read a single revision. No credentials or free text from GitHub enter the board."""
from __future__ import annotations

from typing import Any

from vera_shared.room import qa, qa_landing, qa_source
from vera_shared.timeutil import parse_iso_naive

from dashboard.console import office_qa_github as github

Row = dict[str, Any]


def verdict(reviews: list[Row], sha: str) -> str:
    """The release train requires a whole verdict line on this exact revision."""
    result = "pending"
    for review in reviews:
        if (review.get("commit_id") != sha or review.get("state") == "DISMISSED"
                or review.get("author_association") not in ("OWNER", "MEMBER", "COLLABORATOR")):
            continue
        text = review.get("body") or ""
        lines = set(text.splitlines())
        if review.get("state") == "CHANGES_REQUESTED" or "VERDICT: BLOCK" in lines:
            result = "block"
        elif "VERDICT: PASS" in lines:
            result = "pass"
        elif "BLOCK" in text:
            result = "block"
    return result


async def _reviews(path: str, sha: str) -> str:
    reviews = []
    for page in range(1, 6):
        response = await github._get(path + "/reviews", {"per_page": 100, "page": page})
        reviews.extend(response.json())
        if "next" not in response.links:
            return verdict(reviews, sha)
    raise github.Later("Слишком много страниц отзывов")


def _ci(run: Row | None) -> str:
    if not run:
        return "missing"
    if run["status"] != "completed":
        return "running"
    return "success" if run["conclusion"] == "success" else "failed"


def _activity(run: Row) -> Row:
    updated = run.get("updated_at")
    if not isinstance(updated, str):
        return {}
    try:
        at = parse_iso_naive(updated)
    except ValueError:
        return {}
    return {"status": run["status"], "conclusion": run.get("conclusion"),
            "updated_at": at.isoformat() + "Z"}


async def _release(repo: str, pull: Row, *, ci_run: Row | None = None) -> Row:
    if pull.get(qa_landing.LANDING) != "":
        undo = pull.get(qa_landing.LANDING_REVERT)
        if isinstance(undo, str) and qa.SHA.fullmatch(undo):
            return {"release": "unverified", "revert_sha": undo}
        return {"release": "unverified"}
    if repo not in ("muai", "AIbroker"):
        return {"release": "merged"}
    # The merge of an individual PR may be inside a release batch. Check the tip that actually ran.
    tip = (await github._get(f"/repos/zapleoceo/{repo}/branches/master")).json()["commit"]["sha"]
    if not qa.SHA.fullmatch(tip):
        raise ValueError("invalid base")
    comparison = (await github._get(f"/repos/zapleoceo/{repo}/compare/{pull['merge_commit_sha']}...{tip}",
                                    {"per_page": 1})).json()
    if comparison["behind_by"] != 0:
        return {"release": "unverified"}
    path = f"/repos/zapleoceo/{repo}/actions/workflows/deploy.yml/runs"
    runs = (await github._get(path, {"head_sha": tip, "per_page": 100})).json()
    run = max((r for r in runs["workflow_runs"] if r["event"] in ("push", "workflow_dispatch")
               and r["head_branch"] == "master"
               and r["head_sha"] == tip and r["path"] == ".github/workflows/deploy.yml"),
              key=lambda r: (r["run_number"], r["run_attempt"]), default=None)
    if not run:
        return {"release": "merged"}
    state = _ci(run)
    if state == "success":
        jobs = await github.jobs_of(repo, run)
        state = "deployed" if any(j["name"] == "deploy" and j["conclusion"] == "success" for j in jobs) else "merged"
    result: Row = {"release": state, "deploy_run": int(run["id"]), "tip": tip, "deploy_activity": _activity(run)}
    # compare/{merge}...{tip} already contains the landed commit, even in a release batch.
    if state == "deployed" and ci_run and _ci(ci_run) == "success":
        result.update(_receipt(repo, pull, ci_run, comparison.get("base_commit")))
    return result


def _receipt(repo: str, pull: Row, run: Row, commit: Row | None) -> Row:
    """Optional landing evidence only. The tested checkout must come from the original QA event."""
    try:
        item = {"repo": repo, "pr": pull["number"], "sha": pull["head"]["sha"]}
        if (not commit or pull.get("merged") is not True or pull["state"] != "closed"
                or type(pull["number"]) is not int or qa_source.pull_problem(item, pull)
                or commit["sha"] != pull["merge_commit_sha"] or not qa.SHA.fullmatch(commit["sha"])
                or type(run["id"]) is not int or run["id"] <= 0
                or type(run["run_attempt"]) is not int or run["run_attempt"] != 1
                or run["repository"]["full_name"].lower() != f"zapleoceo/{repo}".lower()
                or len(run["pull_requests"]) != 1 or type(run["pull_requests"][0]["number"]) is not int
                or qa_source.latest_linked_run(item, [run]) is not run):
            return {}
        tree = commit["commit"]["tree"]["sha"]
        if qa.SHA.fullmatch(tree):
            return {"landed_tree": tree, "ci_attempt": 1}
    except (AttributeError, KeyError, TypeError, ValueError):
        # Incomplete optional metadata must not disrupt the board's normal status sync.
        pass
    return {}


async def read(repo: str, number: int) -> Row:
    if repo not in qa.REPOS or type(number) is not int or number <= 0:
        raise ValueError("unsupported PR")
    pull = await github.pull(repo, number)
    sha = pull["head"]["sha"]
    if not qa.SHA.fullmatch(sha) or pull["number"] != number:
        raise ValueError("invalid revision")
    item = {"repo": repo, "sha": sha}
    path = f"/repos/zapleoceo/{repo}/pulls/{number}"
    result: Row = {"sha": sha, "state": "draft" if pull["draft"] else pull["state"]}
    run = qa_source.latest_run(item, await github.runs_of(repo, sha))
    if pull.get("merged"):
        result.update(state="merged")
        result.update(await _release(repo, pull, ci_run=run) if pull["base"]["ref"] == "master"
                      else {"release": "unverified"})
    elif pull["state"] == "open" and pull["base"]["ref"] != "master":
        result["state"] = "other"
    result.update(ci=_ci(run), review=await _reviews(path, sha))
    if run:
        result["ci_run"] = int(run["id"])
        result["ci_activity"] = _activity(run)
    return result
