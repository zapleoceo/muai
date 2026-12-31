"""Сверка падения с публичным API GitHub: факты прогона, новее ли зелёный, PR коммита.

Токен необязателен (`GITHUB_TOKEN`): репозитории публичные. Без него лимит 60 запросов в
час на адрес делится со сторожем карточек. Исчерпан общий лимит (`GithubRateLimited`: 429
или 403 с `x-ratelimit-remaining: 0`) — проход стоит; недоступен отдельный прогон
(404, 5xx, таймаут, странный ответ) — `GithubUnavailable`, у вызывающего ограничено число
попыток.
"""
from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

import httpx

from vera_shared.office.auto_release import SIGNED
from vera_shared.office.auto_release.outside import outside_reason

API = "https://api.github.com"
TIMEOUT_S = 10.0
# GitHub не смог создать задания: сломан файл workflow, не найден общий workflow, отказ по оплате.
STARTUP_FAILURE = "startup_failure"
FAILED = ("failure", "timed_out", STARTUP_FAILURE)
MAX_JOBS = 50
JOBS_PER_PAGE = 100
MAX_JOB_PAGES = 2
JOB_CONCLUSIONS = frozenset((*FAILED, "success", "neutral", "cancelled", "skipped", "action_required", "stale"))
SHA = re.compile("[0-9a-f]{40}")
REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class GithubUnavailable(Exception):
    """Этот прогон сейчас проверить нельзя: нет, сеть, 5xx или неожиданный ответ."""


class GithubRateLimited(GithubUnavailable):
    """Исчерпан общий лимит адреса: ждать надо всем, а не одному прогону."""


@dataclass(frozen=True)
class RunFacts:
    repo: str
    run_id: int
    run_attempt: int
    status: str
    conclusion: str | None
    head_sha: str
    head_branch: str | None
    event: str
    workflow_id: int
    pr_numbers: tuple[int, ...]
    name: str = ""
    path: str = ""
    provider_repo: str | None = None
    head_repo: str | None = None
    run_number: int | None = None
    identity_proven: bool = False
    server_merged: bool = False

    @property
    def never_started(self) -> bool:
        return self.conclusion == STARTUP_FAILURE

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/actions/runs/{self.run_id}"


@dataclass(frozen=True)
class AttemptJobs:
    rows: tuple[dict[str, Any], ...]
    complete: bool = False

    def failures(self) -> tuple[str, ...]:
        return tuple(str(job.get("name")) for job in self.rows if job.get("conclusion") in FAILED)

    def summary(self) -> tuple[tuple[str, ...], str | None]:
        failed = [job for job in self.rows if job.get("conclusion") in FAILED]
        return tuple(str(job.get("name"))[:120] for job in failed)[:MAX_JOBS], outside_reason(failed)


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "vera-office-mail-intake",
               "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=API, headers=_headers(), timeout=TIMEOUT_S,
                             transport=transport)


async def get(http: httpx.AsyncClient, path: str, params: dict[str, Any] | None = None) -> Any:
    try:
        resp = await http.get(path, params=params)
    except httpx.HTTPError as e:
        raise GithubUnavailable(f"{path}: {type(e).__name__}") from e
    limited = resp.status_code == 429 or (
        resp.status_code == 403 and resp.headers.get("x-ratelimit-remaining") == "0")
    if limited:
        raise GithubRateLimited(f"{path}: rate limited")
    if resp.status_code != 200:
        raise GithubUnavailable(f"{path}: HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError as e:
        raise GithubUnavailable(f"{path}: not JSON") from e


def _repo_name(value: Any) -> str | None:
    name = value.get("full_name") if isinstance(value, dict) else None
    return name.casefold() if isinstance(name, str) and REPO_NAME.fullmatch(name) else None


def _facts(repo: str, body: dict[str, Any]) -> RunFacts:
    if not isinstance(body, dict):
        raise TypeError("unexpected run body")
    prs = tuple(int(p["number"]) for p in body.get("pull_requests") or ()
                if isinstance(p, dict) and isinstance(p.get("number"), int))
    provider_repo = _repo_name(body.get("repository"))
    head_repo = _repo_name(body.get("head_repository"))
    number = body.get("run_number")
    identity = (provider_repo == repo.casefold() and head_repo is not None
                and all(type(body.get(k)) is int and body[k] > 0
                        for k in ("id", "run_attempt", "run_number", "workflow_id"))
                and isinstance(body.get("head_branch"), str) and bool(body["head_branch"])
                and isinstance(body.get("head_sha"), str) and bool(SHA.fullmatch(body["head_sha"]))
                and isinstance(body.get("event"), str) and bool(body["event"]))
    return RunFacts(repo=repo, run_id=int(body["id"]), run_attempt=int(body["run_attempt"]),
                    status=str(body["status"]), conclusion=body.get("conclusion"),
                    head_sha=str(body["head_sha"]).lower(), head_branch=body.get("head_branch"),
                    event=str(body["event"]), workflow_id=int(body["workflow_id"]),
                    pr_numbers=prs, name=str(body.get("name") or "")[:120],
                    path=str(body.get("path") or "")[:200],
                    provider_repo=provider_repo, head_repo=head_repo,
                    run_number=number if type(number) is int else None, identity_proven=identity,
                    server_merged=SIGNED in str((body.get("head_commit") or {}).get("message")).splitlines())


async def fetch_run(http: httpx.AsyncClient, repo: str, run_id: int, attempt: int | None = None) -> RunFacts:
    path = f"/repos/{repo}/actions/runs/{run_id}"
    body = await get(http, f"{path}/attempts/{attempt}" if attempt is not None else path)
    try:
        facts = _facts(repo, body)
        if facts.run_id != run_id or attempt is not None and facts.run_attempt != attempt:
            raise GithubUnavailable(f"run {repo}#{run_id}: returned another run")
        return facts
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"run {repo}#{run_id}: unexpected body") from e


async def latest_on_branch(http: httpx.AsyncClient, run: RunFacts, *, completed: bool = True) -> RunFacts | None:
    """Самый новый прогон того же workflow на той же ветке; обычно завершённый."""
    if not run.head_branch:
        return None
    params = {"branch": run.head_branch, "per_page": 1}
    if completed:
        params["status"] = "completed"
    body = await get(http, f"/repos/{run.repo}/actions/workflows/{run.workflow_id}/runs", params)
    runs = body.get("workflow_runs") if isinstance(body, dict) else None
    if not runs:
        return None
    try:
        return _facts(run.repo, runs[0])
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"runs of {run.repo}: unexpected body") from e


async def prs_of_commit(http: httpx.AsyncClient, repo: str, sha: str) -> tuple[int, ...]:
    body = await get(http, f"/repos/{repo}/commits/{sha}/pulls")
    return tuple(int(p["number"]) for p in body or ()
                 if isinstance(p, dict) and isinstance(p.get("number"), int))


async def _branch_pr(http: httpx.AsyncClient, run: RunFacts) -> tuple[int, ...]:
    """Имя ветки переиспользуют: берём только единственный PR, в котором есть упавший коммит."""
    owner = (run.head_repo or run.repo).split("/")[0]
    body = await get(http, f"/repos/{run.repo}/pulls",
                     {"head": f"{owner}:{run.head_branch}", "state": "all", "per_page": 10})
    found = []
    try:
        for pull in body:
            number = int(pull["number"])
            if pull["head"].get("ref") != run.head_branch or _repo_name(pull["head"].get("repo")) != run.head_repo:
                continue
            if str(pull["head"]["sha"]).lower() != run.head_sha:
                commits = await get(http, f"/repos/{run.repo}/pulls/{number}/commits",
                                    {"per_page": 100})
                if all(str(c["sha"]).lower() != run.head_sha for c in commits):
                    continue
            found.append(number)
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"pulls of {run.repo}: unexpected body") from e
    return tuple(found) if len(found) == 1 else ()


async def prs_of_run(http: httpx.AsyncClient, run: RunFacts) -> tuple[int, ...]:
    """PR прогона без pull_requests. Коммит вне основной ветки GitHub связывает только с открытым PR,
    поэтому для закрытого ищем по ветке. Вне push сбой поиска не отменяет само падение."""
    try:
        if run.event == "pull_request" and run.head_branch:
            return await _branch_pr(http, run)
        return await prs_of_commit(http, run.repo, run.head_sha)
    except GithubRateLimited:
        raise
    except GithubUnavailable:
        if run.event == "push":
            raise
        return ()


async def failed_jobs(http: httpx.AsyncClient, run: RunFacts) -> tuple[tuple[str, ...], str | None]:
    """Имена упавших заданий этой попытки — из API, не из письма — и причина, если правка ни при чём."""
    return (await attempt_jobs(http, run)).summary()


def _exact_jobs(run: RunFacts, jobs: list[dict[str, Any]]) -> bool:
    return all(
        type(job.get("id")) is int and job["id"] > 0
        and type(job.get("run_id")) is int and job["run_id"] == run.run_id
        and type(job.get("run_attempt")) is int and job["run_attempt"] == run.run_attempt
        and job.get("head_sha") == run.head_sha
        and isinstance(job.get("name"), str) and bool(job["name"].strip())
        and job.get("status") == "completed"
        and isinstance(job.get("conclusion"), str) and job["conclusion"] in JOB_CONCLUSIONS
        for job in jobs
    )


async def attempt_jobs(http: httpx.AsyncClient, run: RunFacts) -> AttemptJobs:
    """Bounded snapshot. Partial pages can explain a failure but cannot prove safe resolution."""
    if run.never_started:
        return AttemptJobs((), complete=run.identity_proven and run.status == "completed")
    path = f"/repos/{run.repo}/actions/runs/{run.run_id}/attempts/{run.run_attempt}/jobs"
    found: list[dict[str, Any]] = []
    ids: set[int] = set()
    total: int | None = None
    for page in range(1, MAX_JOB_PAGES + 1):
        params = {"per_page": JOBS_PER_PAGE}
        if page > 1:
            params["page"] = page
        try:
            body = await get(http, path, params)
        except GithubRateLimited:
            raise
        except GithubUnavailable:
            if page == 1:
                raise
            break
        jobs = body.get("jobs") if isinstance(body, dict) else None
        if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
            if page == 1:
                raise GithubUnavailable("unexpected GitHub job list")
            break
        found.extend(jobs)
        count = body.get("total_count")
        if (not run.identity_proven or run.status != "completed" or type(count) is not int
                or not 0 < count <= JOBS_PER_PAGE * MAX_JOB_PAGES
                or total is not None and count != total or not jobs
                or len(jobs) != min(JOBS_PER_PAGE, count - (page - 1) * JOBS_PER_PAGE)
                or not _exact_jobs(run, jobs)):
            break
        total = count
        ids.update(job["id"] for job in jobs)
        if len(ids) != len(found):
            break
        if len(found) == total:
            return AttemptJobs(tuple(found), complete=True)
    return AttemptJobs(tuple(found))


async def covers_jobs(http: httpx.AsyncClient, run: RunFacts, source: AttemptJobs) -> bool:
    if not source.complete:
        return False
    failed = Counter(source.failures())
    candidate = await attempt_jobs(http, run)
    if not candidate.complete:
        return False
    successful = Counter(job["name"] for job in candidate.rows if job["conclusion"] == "success")
    return failed <= successful and all(
        job["name"] not in failed or job["conclusion"] == "success" for job in candidate.rows
    )


async def pull_head(http: httpx.AsyncClient, repo: str, number: int) -> str:
    """Полный SHA последнего коммита PR."""
    try:
        sha = str((await get(http, f"/repos/{repo}/pulls/{number}"))["head"]["sha"]).lower()
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"pull {repo}#{number}: unexpected body") from e
    if not SHA.fullmatch(sha):
        raise GithubUnavailable(f"pull {repo}#{number}: unexpected head")
    return sha
