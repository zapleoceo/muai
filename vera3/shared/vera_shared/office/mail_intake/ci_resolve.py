"""Решено ли падение: PR слит и выкладка с ним прошла, либо PR закрыт без слияния. Только факты GitHub.

Слит: PR влит в основную ветку, и на ней есть прогон выкладки этого репозитория, который новее
всех падений (или их успешный перезапуск), содержит коммит слияния, прошёл шаг с квитанцией сервера
о выложенном SHA, и все файлы PR в этой версии те же, что сразу после слияния: откат любым способом
или последующая правка оставляют карточку человеку. Всё, чего нельзя доказать, не решено.
"""
from __future__ import annotations

import json
import os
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
#: репозиторий → (файл workflow, задание, шаг). Шаг проходит, только когда сервер подтвердил
#: `deployed-sha` этого прогона. Нет репозитория в списке — выкладку доказать нечем.
DEPLOY_RECEIPTS = {"zapleoceo/muai": (".github/workflows/deploy.yml", "deploy",
                                      "Trigger restricted deploy")}
#: Квитанции других репозиториев задаёт окружение, а не код: имена workflow, задания и шага берут из
#: самого репозитория. JSON `{"zapleoceo/aibroker": [".github/workflows/cd.yml", "deploy", "Verify"]}`.
RECEIPTS_ENV = "OFFICE_CI_DEPLOY_RECEIPTS"
NOT_DEPLOYED = ("vera3/docs/", "vera3/tests/")
PAGE = 100
MAX_PAGES = 5  # дальше файлы PR не сверить
Failed = tuple[int, int]  # id прогона и попытка


@dataclass(frozen=True)
class Resolution:
    repo: str
    merged: tuple[int, ...]
    closed: tuple[int, ...]
    deploys: tuple[int, ...] = ()
    heads: tuple[tuple[int, str], ...] = ()  # PR и его последний коммит: с ним сверяют сданный на ОТК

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


def receipts() -> dict[str, tuple[str, str, str]]:
    """Встроенные квитанции и записи окружения; испорченная запись не доказывает ничего."""
    found = dict(DEPLOY_RECEIPTS)
    try:
        extra = json.loads(os.environ.get(RECEIPTS_ENV) or "{}")
    except ValueError:
        return found
    for name, spec in (extra.items() if isinstance(extra, dict) else ()):
        if (isinstance(name, str) and isinstance(spec, list) and len(spec) == 3
                and all(isinstance(part, str) and part for part in spec)):
            found[name.lower()] = (spec[0], spec[1], spec[2])
    return found


async def _deployed(http: httpx.AsyncClient, repo: str, run: dict[str, Any]) -> bool:
    path, job_name, step_name = receipts()[repo]
    if str(run["path"]).partition("@")[0] != path:
        return False
    body = await ci_github.get(
        http, f"/repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs",
        {"per_page": PAGE})
    jobs = [job for job in body["jobs"] if job["name"] == job_name]
    return len(jobs) == 1 and jobs[0]["conclusion"] == "success" and any(
        step["name"] == step_name and step["conclusion"] == "success" for step in jobs[0]["steps"])


async def _changed(http: httpx.AsyncClient, repo: str, number: int) -> set[str] | None:
    """Пути, которыми PR меняет то, что выкладывается; None — список не прочитать целиком."""
    paths: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        files = await ci_github.get(http, f"/repos/{repo}/pulls/{number}/files",
                                    {"per_page": PAGE, "page": page})
        for item in files:
            paths.update(str(item[k]) for k in ("filename", "previous_filename") if item.get(k))
        if len(files) < PAGE:
            return {p for p in paths if not p.startswith(NOT_DEPLOYED)}
    return None


async def _tree(http: httpx.AsyncClient, repo: str, sha: str) -> dict[str, str] | None:
    body = await ci_github.get(http, f"/repos/{repo}/git/trees/{sha}", {"recursive": 1})
    if body["truncated"]:
        return None
    return {str(e["path"]): str(e["sha"]) for e in body["tree"] if e["type"] == "blob"}


async def _carries(http: httpx.AsyncClient, repo: str, number: int, merge: str,
                   head: str, deployed: dict[str, str]) -> bool:
    """head содержит слияние, и изменённые PR файлы в нём те же, что в коммите слияния."""
    compared = await ci_github.get(http, f"/repos/{repo}/compare/{merge}...{head}", {"per_page": 1})
    if compared["status"] not in ("ahead", "identical"):
        return False
    paths = await _changed(http, repo, number)
    if paths is None:
        return False
    merged = await _tree(http, repo, merge)
    return merged is not None and all(merged.get(p) == deployed.get(p) for p in paths)


async def _green(http: httpx.AsyncClient, repo: str, workflow: int, base: str,
                 last: Failed, merges: list[tuple[int, str]]) -> int | None:
    """id прогона выкладки, который новее падений и несёт все слияния, иначе None."""
    body = await ci_github.get(
        http, f"/repos/{repo}/actions/workflows/{workflow}/runs",
        {"branch": base, "status": "success", "per_page": RECENT_GREEN})
    for run in body["workflow_runs"]:
        if run["event"] not in DEPLOY_EVENTS or (run["id"], run["run_attempt"]) <= last:
            continue
        head = str(run["head_sha"])
        if not SHA.fullmatch(head) or not await _deployed(http, repo, run):
            return None
        deployed = await _tree(http, repo, head)
        if deployed is None:
            return None
        for number, merge in merges:
            if not await _carries(http, repo, number, merge, head, deployed):
                return None  # новейшая выкладка без этого изменения, старшие не в счёт
        return run["id"]
    return None


async def resolve(http: httpx.AsyncClient, repo: str, prs: Iterable[int],
                  failed: Iterable[Failed], workflows: Iterable[int] = ()) -> Resolution | None:
    """workflows — уже известные из событий; пусто — берутся из самих прогонов."""
    numbers, runs = sorted(set(prs)), sorted(set(failed))
    if not numbers or not runs:
        return None
    merged: list[int] = []
    closed: list[int] = []
    heads: list[tuple[int, str]] = []
    bases: dict[str, list[tuple[int, str]]] = {}
    try:
        for number in numbers:
            pull = await ci_github.get(http, f"/repos/{repo}/pulls/{number}")
            if pull["state"] != "closed":
                return None
            heads.append((number, str(pull["head"]["sha"]).lower()))
            if not pull["merged_at"]:
                closed.append(number)
                continue
            merge = str(pull["merge_commit_sha"]).lower()
            if not SHA.fullmatch(merge) or pull["base"]["ref"] != pull["base"]["repo"]["default_branch"]:
                return None
            merged.append(number)
            bases.setdefault(str(pull["base"]["ref"]), []).append((number, merge))
        if not merged:
            return Resolution(repo, (), tuple(closed), heads=tuple(heads))
        if repo not in receipts():
            return None
        known = set(workflows) or {(await ci_github.fetch_run(http, repo, run_id)).workflow_id
                                   for run_id, _ in runs}
        deploys: list[int] = []
        for base, merges in bases.items():
            for workflow in sorted(known):
                green = await _green(http, repo, workflow, quote(base, safe="/"), runs[-1], merges)
                if green is None:
                    return None
                deploys.append(green)
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"{repo}: unexpected body") from e
    return Resolution(repo, tuple(merged), tuple(closed), tuple(deploys), tuple(heads))


async def already_shipped(http: httpx.AsyncClient, run: RunFacts, prs: tuple[int, ...]) -> bool:
    """Письмо опоздало: PR уже выложен или закрыт. Не проверилось — считаем падение живым."""
    try:
        return bool(await resolve(http, run.repo, prs, ((run.run_id, run.run_attempt),),
                                  (run.workflow_id,)))
    except GithubRateLimited:
        raise
    except GithubUnavailable:
        return False
