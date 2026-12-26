"""Статус PR из публичного API GitHub: влит ли и прошёл ли выкат его merge-коммита.

Без токена: оба репозитория публичные, поэтому секретов нет ни в запросе, ни в логах.
Лимит без токена — 60 запросов в час на адрес, поэтому у прохода есть бюджет, а ответ
кешируется: «влит и выкачен» не меняется никогда, остальное перепроверяется через TTL.
«Выкачен» = у успешного push-прогона на merge-коммите есть успешный job со словом deploy.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from vera_shared.office.janitor.prs import PrRef, PrStatus

log = logging.getLogger(__name__)
API = "https://api.github.com"
HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "vera-office-janitor",
           "X-GitHub-Api-Version": "2022-11-28"}
TIMEOUT_S = 10.0
CALLS_PER_PASS = 12
RECHECK_S = 30 * 60
MAX_RUNS = 2
CACHE_MAX = 500


class GithubUnavailable(Exception):
    """Лимит, сеть или неожиданный ответ: статус неизвестен, вердикта по PR не будет."""


@dataclass
class _Budget:
    left: int


@dataclass
class PrStatusCache:
    entries: dict[PrRef, tuple[float, PrStatus]] = field(default_factory=dict)

    def get(self, ref: PrRef, now_s: float) -> PrStatus | None:
        hit = self.entries.get(ref)
        if hit is None:
            return None
        at, status = hit
        return status if status.deployed or now_s - at < RECHECK_S else None

    def put(self, ref: PrRef, status: PrStatus, now_s: float) -> None:
        if len(self.entries) >= CACHE_MAX:
            self.entries.pop(next(iter(self.entries)))
        self.entries[ref] = (now_s, status)


_cache = PrStatusCache()


def get_cache() -> PrStatusCache:
    return _cache


async def _get(client: httpx.AsyncClient, budget: _Budget, path: str,
               params: dict[str, Any] | None = None) -> dict[str, Any]:
    if budget.left <= 0:
        raise GithubUnavailable("call budget for this pass is spent")
    budget.left -= 1
    try:
        resp = await client.get(f"{API}{path}", params=params)
    except httpx.HTTPError as e:
        raise GithubUnavailable(f"{type(e).__name__}") from e
    if resp.status_code in (403, 429):
        budget.left = 0
        raise GithubUnavailable(f"rate limited ({resp.status_code})")
    if resp.status_code != 200:
        raise GithubUnavailable(f"HTTP {resp.status_code} for {path}")
    body = resp.json()
    if not isinstance(body, dict):
        raise GithubUnavailable(f"unexpected body for {path}")
    return body


async def _deploy_run(client: httpx.AsyncClient, budget: _Budget, repo: str,
                      sha: str) -> str | None:
    runs = (await _get(client, budget, f"/repos/{repo}/actions/runs",
                       {"head_sha": sha, "event": "push", "per_page": 20})).get("workflow_runs")
    ok = [r for r in runs or [] if r.get("conclusion") == "success"][:MAX_RUNS]
    for run in ok:
        jobs = (await _get(client, budget, f"/repos/{repo}/actions/runs/{run['id']}/jobs",
                           {"per_page": 100})).get("jobs") or []
        if any("deploy" in str(j.get("name", "")).lower() and j.get("conclusion") == "success"
               for j in jobs):
            return str(run.get("html_url") or "")
    return None


async def _fetch(client: httpx.AsyncClient, budget: _Budget, ref: PrRef) -> PrStatus:
    pr = await _get(client, budget, f"/repos/{ref.repo}/pulls/{ref.number}")
    sha = pr.get("merge_commit_sha")
    if not pr.get("merged") or not isinstance(sha, str):
        return PrStatus(merged=False, deployed=False, state=pr.get("state"))
    run = await _deploy_run(client, budget, ref.repo, sha)
    return PrStatus(merged=True, deployed=run is not None, merge_sha=sha, deploy_run_url=run)


async def pr_statuses(refs: list[PrRef], *, calls: int = CALLS_PER_PASS,
                      cache: PrStatusCache | None = None,
                      transport: httpx.AsyncBaseTransport | None = None,
                      ) -> dict[PrRef, PrStatus | None]:
    """Статус каждого PR; None — узнать не удалось (лимит, сеть, бюджет прохода)."""
    cache = cache if cache is not None else _cache
    budget, out = _Budget(calls), {}
    now_s = time.monotonic()
    async with httpx.AsyncClient(headers=HEADERS, timeout=TIMEOUT_S,
                                 transport=transport) as client:
        for ref in refs:
            cached = cache.get(ref, now_s)
            if cached is not None:
                out[ref] = cached
                continue
            try:
                status = await _fetch(client, budget, ref)
            except GithubUnavailable as e:
                log.warning("janitor: GitHub status of %s unknown: %s", ref.short, e)
                out[ref] = None
                continue
            cache.put(ref, status, now_s)
            out[ref] = status
    return out
