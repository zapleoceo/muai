"""GitHub reads of the reviewer. Repositories are public and no token is used: 60 requests per hour are shared."""
from __future__ import annotations

import time
from typing import Any

import httpx
from vera_shared.office.mail_intake import ci_github
from vera_shared.room import qa_landing, qa_source

Row = dict[str, Any]
DIFFS = 4
_blocked_until = 0.0
_diffs: dict[tuple[str, str, str], str] = {}


class Later(Exception):
    """GitHub cannot answer now. It says nothing about the submitted code."""

    def __init__(self, reason: str, seconds: int = 60) -> None:
        super().__init__(reason)
        self.reason, self.seconds = reason, seconds


class Missing(Exception):
    """GitHub has no such pull request, or cannot build its whole diff."""


def _pause(headers: httpx.Headers) -> int:
    """Seconds until the limit resets, from the headers of the refusal."""
    try:
        seconds = float(headers.get("retry-after") or float(headers["x-ratelimit-reset"]) - time.time())
    except (KeyError, ValueError):
        seconds = 300
    return int(min(max(seconds, 60), 3600)) + 1


async def _get(path: str, params: Row | None = None, accept: str | None = None) -> httpx.Response:
    global _blocked_until
    if (left := _blocked_until - time.time()) > 0:
        raise Later("Лимит GitHub исчерпан", int(left) + 1)
    try:
        async with ci_github.client() as http:
            response = await http.get(path, params=params, headers={"Accept": accept} if accept else None)
    except httpx.HTTPError as exc:
        raise Later(f"GitHub недоступен: {type(exc).__name__}") from exc
    if response.status_code in (403, 429):
        seconds = _pause(response.headers)
        _blocked_until = time.time() + seconds
        raise Later("Лимит GitHub исчерпан", seconds)
    if response.status_code in (404, 406, 422):
        raise Missing(f"GitHub ответил {response.status_code}")
    if response.status_code != 200:
        raise Later(f"GitHub ответил {response.status_code}")
    return response


async def recent_runs(repo: str) -> list[Row]:
    """The last hundred pull request runs of the project CI: one request covers every waiting card."""
    path = f"/repos/zapleoceo/{repo}/actions/workflows/{qa_source.WORKFLOWS[repo]}.yml/runs"
    body = (await _get(path, {"event": "pull_request", "per_page": 100, "exclude_pull_requests": "true"})).json()
    return list(body["workflow_runs"])


async def runs_of(repo: str, sha: str) -> list[Row]:
    body = (await _get(f"/repos/zapleoceo/{repo}/actions/runs",
                       {"event": "pull_request", "head_sha": sha, "per_page": 100})).json()
    return list(body["workflow_runs"])


async def jobs_of(repo: str, run: Row) -> list[Row]:
    """All jobs of exactly this attempt of the run."""
    body = (await _get(f"/repos/zapleoceo/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs",
                       {"per_page": 100})).json()
    if body["total_count"] > len(body["jobs"]):
        raise Later("GitHub отдал не все задания прогона")
    return list(body["jobs"])


async def pull(repo: str, number: int) -> Row:
    async def read(path: str, params: Row) -> Any:
        return (await _get(path, params)).json()
    return await qa_landing.with_landing(read, repo, (await _get(f"/repos/zapleoceo/{repo}/pulls/{number}")).json())


async def review_runs(item: Row, pull: Row, runs: list[Row]) -> list[Row]:
    """After merge GitHub drops pull_requests. Only recover a unique branch, time, base and tree match."""
    if pull.get("merged") is not True or pull.get(qa_landing.LANDING) != "" or pull.get("number") != item["pr"]:
        return runs
    branch = pull["head"].get("ref")
    start, end = pull.get("created_at"), pull.get("merged_at")
    if not branch or not start or not end or qa_source.pull_problem(item, pull):
        return runs
    candidates = [r for r in runs if not r.get("pull_requests") and qa_source.own_run(item, r)
                  and r.get("head_branch") == branch and start <= (r.get("created_at") or "") <= end]
    if not candidates:
        return runs
    root = f"/repos/zapleoceo/{item['repo']}"
    related = (await _get(root + "/pulls", {"head": "zapleoceo:" + branch, "state": "all", "per_page": 2})).json()
    if len(related) != 1 or related[0]["number"] != item["pr"]:
        return runs
    base, sha = pull["base"]["sha"], item["sha"]
    compare = (await _get(f"{root}/compare/{base}...{sha}")).json()
    if compare.get("merge_base_commit", {}).get("sha") != base or not compare.get("commits"):
        return runs
    head = compare["commits"][-1]
    if head["sha"] != sha:
        return runs
    tree = head["commit"]["tree"]["sha"]
    link = {"number": item["pr"], "base": {"sha": base}, "head": {"sha": sha}}
    return [dict(r, pull_requests=[link]) if r in candidates and (r.get("head_commit") or {}).get("tree_id") == tree
            else r for r in runs]


async def diff(repo: str, base: str, sha: str) -> str:
    """The comparison of two commits never changes, so the parts of one review share a single request."""
    key = (repo, base, sha)
    if key not in _diffs:
        response = await _get(f"/repos/zapleoceo/{repo}/compare/{base}...{sha}",
                              accept="application/vnd.github.diff")
        while len(_diffs) >= DIFFS:
            _diffs.pop(next(iter(_diffs)))
        _diffs[key] = response.content.decode("utf-8", errors="replace")
    return _diffs[key]
