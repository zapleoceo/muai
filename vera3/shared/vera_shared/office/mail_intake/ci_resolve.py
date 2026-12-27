"""Решено ли падение: PR слит и выкладка с ним прошла, либо PR закрыт без слияния. Только факты GitHub.

Слит: PR влит в основную ветку, и у каждого workflow, чьи прогоны падали, на ней есть зелёный
прогон (push или ручной), который новее всех этих падений, содержит коммит слияния и успешно
выполнил задание выкладки. Всё, чего нельзя доказать, считается нерешённым.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from vera_shared.office.mail_intake import ci_github
from vera_shared.office.mail_intake.ci_github import (
    SHA,
    GithubRateLimited,
    GithubUnavailable,
    RunFacts,
)

DEPLOY_EVENTS = ("push", "workflow_dispatch")
RECENT_GREEN = 5
DEPLOY_JOB = "deploy"


@dataclass(frozen=True)
class Resolution:
    repo: str
    merged: tuple[int, ...]
    closed: tuple[int, ...]
    deploys: tuple[int, ...] = ()

    def proof(self) -> str:
        base = f"https://github.com/{self.repo}"
        parts = []
        if self.merged:
            runs = ", ".join(f"{base}/actions/runs/{n}" for n in self.deploys)
            parts.append("Слиты и выложены: " + ", ".join(f"{base}/pull/{n}" for n in self.merged)
                         + f". Зелёный прогон с выкладкой: {runs}")
        if self.closed:
            parts.append("Закрыты без слияния: "
                         + ", ".join(f"{base}/pull/{n}" for n in self.closed))
        return "Инцидент CI закрыт по факту GitHub. " + " ".join(parts)

    def data(self) -> dict[str, Any]:
        return {"repo": self.repo, "merged": list(self.merged), "closed": list(self.closed),
                "deploys": list(self.deploys)}


async def _deployed(http: httpx.AsyncClient, repo: str, run_id: int, attempt: int) -> bool:
    body = await ci_github.get(http, f"/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs",
                               {"per_page": 100})
    deploys = [job["conclusion"] for job in body["jobs"]
               if str(job["name"]).casefold().startswith(DEPLOY_JOB)]
    return bool(deploys) and all(c == "success" for c in deploys)


async def _contains(http: httpx.AsyncClient, repo: str, merge: str, head: str) -> bool:
    body = await ci_github.get(http, f"/repos/{repo}/compare/{merge}...{head}", {"per_page": 1})
    return body["status"] in ("ahead", "identical")


async def _green(http: httpx.AsyncClient, repo: str, workflow: int, base: str,
                 after_run: int, merges: list[str]) -> int | None:
    """id зелёного прогона, который новее падений и несёт все слияния, иначе None."""
    body = await ci_github.get(
        http, f"/repos/{repo}/actions/workflows/{workflow}/runs",
        {"branch": base, "status": "success", "per_page": RECENT_GREEN})
    for run in body["workflow_runs"]:
        if run["event"] not in DEPLOY_EVENTS or run["id"] <= after_run:
            continue
        head = str(run["head_sha"])
        for merge in merges:
            if not await _contains(http, repo, merge, head):
                return None  # новейший зелёный ещё без этого слияния, старшие тем более
        return run["id"] if await _deployed(http, repo, run["id"], run["run_attempt"]) else None
    return None


async def resolve(http: httpx.AsyncClient, repo: str, prs: Iterable[int],
                  failed_runs: Iterable[int], workflows: Iterable[int] = ()) -> Resolution | None:
    """workflows — уже известные из событий; пусто — берутся из самих прогонов."""
    numbers, runs = sorted(set(prs)), sorted(set(failed_runs))
    if not numbers or not runs:
        return None
    merged: list[int] = []
    closed: list[int] = []
    bases: dict[str, list[str]] = {}
    try:
        for number in numbers:
            pull = await ci_github.get(http, f"/repos/{repo}/pulls/{number}")
            if pull["state"] != "closed":
                return None
            if not pull["merged_at"]:
                closed.append(number)
                continue
            merge = str(pull["merge_commit_sha"]).lower()
            if not SHA.fullmatch(merge) or pull["base"]["ref"] != pull["base"]["repo"]["default_branch"]:
                return None
            merged.append(number)
            bases.setdefault(str(pull["base"]["ref"]), []).append(merge)
        if not merged:
            return Resolution(repo, (), tuple(closed))
        known = set(workflows) or {(await ci_github.fetch_run(http, repo, n)).workflow_id
                                   for n in runs}
        deploys: list[int] = []
        for base, merges in bases.items():
            for workflow in sorted(known):
                green = await _green(http, repo, workflow, quote(base, safe="/"), runs[-1], merges)
                if green is None:
                    return None
                deploys.append(green)
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"{repo}: unexpected body") from e
    return Resolution(repo, tuple(merged), tuple(closed), tuple(deploys))


async def already_shipped(http: httpx.AsyncClient, run: RunFacts, prs: tuple[int, ...]) -> bool:
    """Письмо опоздало: PR уже выложен или закрыт. Не проверилось — считаем падение живым."""
    try:
        return bool(await resolve(http, run.repo, prs, (run.run_id,), (run.workflow_id,)))
    except GithubRateLimited:
        raise
    except GithubUnavailable:
        return False
