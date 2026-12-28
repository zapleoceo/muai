"""GitHub reads of the reviewer. Repositories are public and no token is used: 60 requests per hour are shared."""
from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime
from typing import Any

import httpx
from vera_shared.office.mail_intake import ci_github
from vera_shared.room import qa_landing, qa_proposal, qa_source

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


async def dropped_proposal(repo: str, number: int, pull: Row) -> str | None:
    async def read(path: str, params: Row) -> Any:
        try:
            return (await _get(path, params)).json()
        except Missing:
            return None
    return await qa_proposal.dropped_unapplied(read, f"/repos/zapleoceo/{repo}", number, pull)


async def preview_checkout(repo: str, run: Row) -> bool:
    """AIbroker intentionally skips its tested-tree job on a green short PR run."""
    if repo != "AIbroker" or run.get("conclusion") != "success" or type(run.get("run_attempt")) is not int:
        return False
    try:
        jobs = await jobs_of(repo, run)
    except Missing:
        return False
    return any(j.get("name") == "Tested tree receipt" and j.get("status") == "completed"
               and j.get("conclusion") == "skipped" and j.get("run_id") == run["id"]
               and j.get("head_sha") == run["head_sha"] and j.get("run_attempt") == run["run_attempt"]
               for j in jobs)


async def checkout_tree(item: Row, pull: Row, run: Row) -> str | None:
    """The checked out merge and both parents from this attempt, never the source tree."""
    result = await checkout_proof(item, run)
    return result[1] if result and result[0] == pull["base"]["sha"] else None


async def checkout_proof(item: Row, run: Row, *, historical: bool = False) -> tuple[str, str] | None:
    """Historical base and tested tree from the immutable checkout receipt and Git commit."""
    try:
        return await _checkout(item, run, historical=historical)
    except Missing:
        return None


async def landed_tree(repo: str, pull: Row) -> str | None:
    """The tree of the commit GitHub records as merged, not a later head of the base branch."""
    merge = pull.get("merge_commit_sha")
    if not isinstance(merge, str) or not ci_github.SHA.fullmatch(merge):
        return None
    try:
        commit = (await _get(f"/repos/zapleoceo/{repo}/git/commits/{merge}")).json()
    except Missing:
        return None
    if not isinstance(commit, dict) or commit.get("sha") != merge or not isinstance(commit.get("tree"), dict):
        return None
    tree = commit["tree"].get("sha")
    return tree if isinstance(tree, str) and ci_github.SHA.fullmatch(tree) else None


_RECEIPT = re.compile(r"qa-checkout-([1-9][0-9]*)-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{40})")
_JOB_RECEIPT = re.compile(r"qa-checkout-v2-([1-9][0-9]*)-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{40})-([0-9a-f]{64})")


def _at(value):
    try:
        result = datetime.fromisoformat(value)
        return result if result.tzinfo else None
    except (TypeError, ValueError):
        return None


def _artifact_matches(a: Row, run: Row) -> bool:
    source = a.get("workflow_run") or {}
    return (not a.get("expired") and source.get("id") == run["id"]
            and source.get("head_sha") == run["head_sha"])


async def _rerun_proof(item: Row, run: Row, docs: list, receipts: list, current: list) -> tuple | None:
    """Verify all actually rerun checkout jobs, including docs when rerun.
    Inherited work also needs a nonexpired earlier docs receipt of the same checkout."""
    start = _at(run.get("run_started_at"))
    attempt = run["run_attempt"]
    if not start or attempt < 2 or len(current) > 1:
        return None
    prior_docs = [(a, m) for a, m in docs if int(m[1]) < attempt]
    valid_prior = [(a, m) for a, m in prior_docs
                   if _artifact_matches(a, run) and (_at(a.get("created_at")) or start) < start]
    older = {m.groups()[1:] for _, m in valid_prior}
    doc = current[0][0] if current else None
    if doc:
        if not _artifact_matches(doc, run):
            return None
        proof = current[0][1].groups()[1:]
    elif len(older) == 1:
        proof = next(iter(older))
    else:
        return None
    found = {}
    for a, m in receipts:
        if int(m[1]) != attempt:
            continue
        if not _artifact_matches(a, run) or m.groups()[1:5] != proof or m[6] in found:
            return None
        found[m[6]] = a
    expected = set()
    inherited = False
    docs_seen = False
    current_count = 0
    for job in await jobs_of(item["repo"], run):
        if job.get("conclusion") == "skipped":
            continue
        began, ended = _at(job.get("started_at")), _at(job.get("completed_at"))
        if not began or not ended:
            return None
        checkouts = [s for s in job.get("steps") or [] if s.get("name") == "Run actions/checkout@v7"]
        if not checkouts and job.get("name") in {"deploy", "notify"}:
            continue
        if (job.get("run_id") != run["id"] or job.get("head_sha") != run["head_sha"]
                or job.get("status") != "completed" or job.get("conclusion") != "success"
                or not isinstance(job.get("name"), str) or len(checkouts) != 1
                or checkouts[0].get("conclusion") != "success"):
            return None
        if began < start:
            if ended > start:
                return None
            inherited = True  # jobs API can label inherited job ids with the latest attempt
            continue
        if job.get("run_attempt") != attempt:
            return None
        current_count += 1
        if job["name"] == "docs":
            proof_at = _at((doc or {}).get("created_at"))
            if docs_seen or not proof_at or not began <= proof_at <= ended:
                return None
            docs_seen = True
            continue
        slot = hashlib.sha256(job["name"].encode()).hexdigest()
        proof_at = _at((found.get(slot) or {}).get("created_at"))
        if slot in expected or not proof_at or not began <= proof_at <= ended:
            return None
        expected.add(slot)
    if inherited and (len(valid_prior) != len(prior_docs) or older != {proof}):
        return None
    if doc and not docs_seen or not doc and not inherited:
        return None
    return proof if current_count and expected == found.keys() else None


async def _checkout(item: Row, run: Row, *, historical: bool) -> tuple[str, str] | None:
    if type(run.get("run_attempt")) is not int or run["run_attempt"] < 1:
        return None
    path = f"/repos/zapleoceo/{item['repo']}/actions/runs/{run['id']}/artifacts"
    page = (await _get(path, {"per_page": 100})).json()
    if page["total_count"] > len(page["artifacts"]):
        return None
    prefix = f"qa-checkout-{run['run_attempt']}-"
    job_prefix = f"qa-checkout-v2-{run['run_attempt']}-"
    if any(a["name"].startswith(prefix) and not _RECEIPT.fullmatch(a["name"])
           or a["name"].startswith(job_prefix) and not _JOB_RECEIPT.fullmatch(a["name"]) for a in page["artifacts"]):
        return None
    docs = [(a, m) for a in page["artifacts"] if (m := _RECEIPT.fullmatch(a["name"]))]
    jobs = [(a, m) for a in page["artifacts"] if (m := _JOB_RECEIPT.fullmatch(a["name"]))]
    current = [(a, m) for a, m in docs if int(m[1]) == run["run_attempt"]]
    if run["run_attempt"] == 1:
        if len(current) != 1 or current[0][0].get("expired"):
            return None
        if historical and (current[0][0].get("expired") is not False or not _artifact_matches(current[0][0], run)):
            return None
        parts = current[0][1].groups()[1:]
    else:
        parts = await _rerun_proof(item, run, docs, jobs, current)
    if not parts:
        return None
    merge, base, head, tree = parts
    if head != item["sha"]:
        return None
    commit = (await _get(f"/repos/zapleoceo/{item['repo']}/git/commits/{merge}")).json()
    if [p["sha"] for p in commit["parents"]] != [base, head] or commit["tree"]["sha"] != tree:
        return None
    return base, tree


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
