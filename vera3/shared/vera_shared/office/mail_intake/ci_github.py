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
from dataclasses import dataclass
from typing import Any

import httpx

API = "https://api.github.com"
TIMEOUT_S = 10.0
FAILED = ("failure", "timed_out")
MAX_JOBS = 5
SHA = re.compile("[0-9a-f]{40}")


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

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/actions/runs/{self.run_id}"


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


async def _get(http: httpx.AsyncClient, path: str, params: dict[str, Any] | None = None) -> Any:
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
    return resp.json()


def _facts(repo: str, body: dict[str, Any]) -> RunFacts:
    prs = tuple(int(p["number"]) for p in body.get("pull_requests") or ()
                if isinstance(p, dict) and isinstance(p.get("number"), int))
    return RunFacts(repo=repo, run_id=int(body["id"]), run_attempt=int(body["run_attempt"]),
                    status=str(body["status"]), conclusion=body.get("conclusion"),
                    head_sha=str(body["head_sha"]).lower(), head_branch=body.get("head_branch"),
                    event=str(body["event"]), workflow_id=int(body["workflow_id"]),
                    pr_numbers=prs, name=str(body.get("name") or "")[:120])


async def fetch_run(http: httpx.AsyncClient, repo: str, run_id: int) -> RunFacts:
    body = await _get(http, f"/repos/{repo}/actions/runs/{run_id}")
    try:
        return _facts(repo, body)
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"run {repo}#{run_id}: unexpected body") from e


async def latest_on_branch(http: httpx.AsyncClient, run: RunFacts) -> RunFacts | None:
    """Самый новый завершённый прогон того же workflow на той же ветке."""
    if not run.head_branch:
        return None
    body = await _get(http, f"/repos/{run.repo}/actions/workflows/{run.workflow_id}/runs",
                      {"branch": run.head_branch, "status": "completed", "per_page": 1})
    runs = body.get("workflow_runs") if isinstance(body, dict) else None
    if not runs:
        return None
    try:
        return _facts(run.repo, runs[0])
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"runs of {run.repo}: unexpected body") from e


async def prs_of_commit(http: httpx.AsyncClient, repo: str, sha: str) -> tuple[int, ...]:
    body = await _get(http, f"/repos/{repo}/commits/{sha}/pulls")
    return tuple(int(p["number"]) for p in body or ()
                 if isinstance(p, dict) and isinstance(p.get("number"), int))


async def failed_jobs(http: httpx.AsyncClient, run: RunFacts) -> tuple[str, ...]:
    """Имена упавших заданий этой попытки — из API, не из письма."""
    body = await _get(http, f"/repos/{run.repo}/actions/runs/{run.run_id}/attempts/"
                            f"{run.run_attempt}/jobs", {"per_page": 50})
    jobs = body.get("jobs") if isinstance(body, dict) else None
    return tuple(str(j.get("name"))[:120] for j in jobs or ()
                 if isinstance(j, dict) and j.get("conclusion") in FAILED)[:MAX_JOBS]


async def pull_head(http: httpx.AsyncClient, repo: str, number: int) -> str:
    """Полный SHA последнего коммита PR."""
    try:
        sha = str((await _get(http, f"/repos/{repo}/pulls/{number}"))["head"]["sha"]).lower()
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"pull {repo}#{number}: unexpected body") from e
    if not SHA.fullmatch(sha):
        raise GithubUnavailable(f"pull {repo}#{number}: unexpected head")
    return sha


async def check_conclusion(http: httpx.AsyncClient, repo: str, sha: str, name: str) -> str | None:
    """Итог последней попытки проверки на этом коммите. None: её ещё нет или она не закончена."""
    try:
        body = await _get(http, f"/repos/{repo}/commits/{sha}/check-runs",
                          {"check_name": name, "filter": "latest", "per_page": 100})
        last = max((run for run in body["check_runs"] if run["name"] == name),
                   key=lambda run: int(run["id"]), default=None)
        return last["conclusion"] if last and last["status"] == "completed" else None
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"checks of {repo}@{sha}: unexpected body") from e
