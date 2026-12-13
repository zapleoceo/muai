"""Сверка падения с публичным API GitHub: факты прогона, новее ли зелёный, PR коммита.

Токен необязателен (`GITHUB_TOKEN`): репозитории публичные. Без него лимит 60 запросов в
час на адрес делится со сторожем карточек, поэтому на 403/429 проход останавливается, а
курсор не двигается — письмо разберётся в следующем проходе.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

API = "https://api.github.com"
TIMEOUT_S = 10.0
FAILED = ("failure", "timed_out")


class GithubUnavailable(Exception):
    """Лимит, сеть или неожиданный ответ: проверить прогон сейчас нельзя."""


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
                    pr_numbers=prs)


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
