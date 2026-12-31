"""Слияние с выкладкой, закрытый PR или новый зелёный SHA старого PR-инцидента. Только факты GitHub.

Слит: PR влит в основную ветку, и на ней есть прогон выкладки этого репозитория, который новее
всех падений (или их успешный перезапуск), содержит коммит слияния, прошёл шаг с квитанцией сервера
о выложенном SHA, и все файлы PR в этой версии те же, что сразу после слияния: откат любым способом
или последующая правка оставляют карточку человеку. Всё, чего нельзя доказать, не решено.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote

import httpx

from vera_shared.office.deploy_runs import is_deploy_run
from vera_shared.office.mail_intake import ci_attempts, ci_github, ci_green_head, ci_listener
from vera_shared.office.mail_intake.ci_github import (
    SHA,
    GithubRateLimited,
    GithubUnavailable,
    RunFacts,
)

RECENT_RUNS = 5
AIBROKER_REPO = "zapleoceo/aibroker"
# AIbroker's older workflow used the same step name before requiring an exact server receipt.
EXACT_DEPLOY_SINCE = {AIBROKER_REPO: "e958e349503a0742316398b8779b867893b52e96"}
RECEIPTS_ENV = "OFFICE_CI_DEPLOY_RECEIPTS"
# SIM prints the server revision but does not compare it in the workflow.
RESTRICTED = (".github/workflows/deploy.yml", "deploy", "Trigger restricted deploy")
SIM = "zapleoceo/sim"
MUAI = "zapleoceo/muai"
DEPLOY_RECEIPTS = {MUAI: RESTRICTED, AIBROKER_REPO: RESTRICTED,
                   SIM: (".github/workflows/ci.yml", "Deploy production", "Readiness smoke")}
NOT_DEPLOYED = ("vera3/docs/", "vera3/tests/")
PAGE = 100
MAX_FILES = 3000  # GitHub truncates the PR files endpoint here.
Tree = dict[str, tuple[str, str, str]]
Failed = tuple[int, int]  # id прогона и попытка


@dataclass(frozen=True)
class DeployDrift:
    merge: str
    deployed: str
    run_id: int
    attempt: int
    changed_paths: int


@dataclass(frozen=True)
class Resolution:
    repo: str
    merged: tuple[int, ...]
    closed: tuple[int, ...]
    deploys: tuple[int, ...] = ()
    heads: tuple[tuple[int, str], ...] = ()  # PR и его последний коммит: с ним сверяют сданный на ОТК
    green: ci_green_head.Green | None = None

    def proof(self) -> str:
        base = f"https://github.com/{self.repo}"
        if self.green:
            old, new = self.green.failed, self.green
            if self.merged:
                return (f"Восстановлен CI Listener после {base}/pull/{old.pr}: "
                        f"{base}/actions/runs/{old.run_id} → {base}/actions/runs/{new.run_id} ({new.sha}). "
                        "Установка на устройстве проверяется отдельно.")
            return (f"Инцидент CI закрыт. Открытый PR {base}/pull/{old.pr}, workflow {old.workflow}. "
                    f"После сбоя {base}/actions/runs/{old.run_id}/attempts/{old.attempt} ({old.sha}) "
                    f"текущий SHA {new.sha} прошёл {base}/actions/runs/{new.run_id}/attempts/{new.attempt}.")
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
        if self.green:
            return {"repo": self.repo, "listener_ci" if self.merged else "green_head": asdict(self.green)}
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
            found.setdefault(name.lower(), (spec[0], spec[1], spec[2]))
    return found


async def _sim_revision(http: httpx.AsyncClient, job: dict, step: dict, head: str) -> bool:
    """Only the final remote cat in the smoke step counts, never checkout or cleanup output."""
    start, end = step.get("started_at"), step.get("completed_at")
    if (type(job.get("id")) is not int or not isinstance(head, str) or not SHA.fullmatch(head)
            or job.get("head_sha") != head or not isinstance(start, str) or not isinstance(end, str)):
        return False
    try:
        async with http.stream("GET", f"/repos/{SIM}/actions/jobs/{job['id']}/logs", follow_redirects=True) as resp:
            if resp.status_code != 200:
                return False
            data = bytearray()
            async for chunk in resp.aiter_bytes():
                if len(data) + len(chunk) > 2_000_000:
                    return False
                data.extend(chunk)
    except httpx.HTTPError:
        return False
    groups = re.split(rb"(?m)^\d{4}-\d\d-\d\dT[\d:.]+Z ##\[group\]Run ", data)[1:]
    receipt = [part for part in groups if b"cat /var/www/sim/REVISION" in part.partition(b"##[endgroup]")[0]]
    if len(receipt) != 1 or receipt[0] == groups[-1]:
        return False
    output = receipt[0].partition(b"##[endgroup]")[2].rstrip(b"\r\n").splitlines()
    stamp = rb"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z ([0-9a-f]{40})"
    match = re.fullmatch(stamp, output[-1]) if output else None
    if not match or any(re.fullmatch(stamp, line) for line in output[:-1]):
        return False
    return match[2] == head.encode() and start <= match[1].decode() + "Z" <= end


async def _deployed(http: httpx.AsyncClient, repo: str, run: dict[str, Any]) -> bool:
    path, job_name, step_name = receipts()[repo]
    if str(run["path"]).partition("@")[0] != path:
        return False
    body = await ci_github.get(
        http, f"/repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs",
        {"per_page": PAGE})
    if type(body.get("total_count")) is not int or body["total_count"] != len(body["jobs"]):
        return False
    jobs = [job for job in body["jobs"] if job["name"] == job_name]
    if len(jobs) != 1 or jobs[0]["conclusion"] != "success":
        return False
    job = jobs[0]
    if (job.get("run_id") != run["id"] or job.get("run_attempt") != run["run_attempt"]
            or job.get("head_sha") != run["head_sha"]):
        return False
    steps = [step for step in job["steps"] if step["name"] == step_name]
    if len(steps) != 1 or steps[0]["conclusion"] != "success":
        return False
    if minimum := EXACT_DEPLOY_SINCE.get(repo):
        compared = await ci_github.get(http, f"/repos/{repo}/compare/{minimum}...{run['head_sha']}",
                                        {"per_page": 1})
        return compared["status"] in ("ahead", "identical")
    return repo != SIM or await _sim_revision(http, job, steps[0], run["head_sha"])


async def _changed(http: httpx.AsyncClient, repo: str, number: int, count: int) -> set[str] | None:
    """Compare the complete files list with the PR count, including both ends of a rename."""
    if type(count) is not int or not 0 < count <= MAX_FILES:
        return None
    names: set[str] = set()
    previous: set[str] = set()
    for offset in range(0, count, PAGE):
        files = await ci_github.get(http, f"/repos/{repo}/pulls/{number}/files",
                                    {"per_page": PAGE, "page": 1 + offset // PAGE})
        if not isinstance(files, list) or len(files) != min(PAGE, count - offset):
            return None
        for item in files:
            name = item.get("filename")
            if not isinstance(name, str) or not name or name in names:
                return None
            names.add(name)
            if item.get("status") == "renamed" or "previous_filename" in item:
                old = item.get("previous_filename")
                if not isinstance(old, str) or not old:
                    return None
                previous.add(old)
    paths = names | previous
    return {p for p in paths if not p.startswith(NOT_DEPLOYED)} if repo == "zapleoceo/muai" else paths


async def _tree(http: httpx.AsyncClient, repo: str, sha: str) -> Tree | None:
    body = await ci_github.get(http, f"/repos/{repo}/git/trees/{sha}", {"recursive": 1})
    if body.get("truncated") is not False or not body.get("tree"):
        return None
    entries: Tree = {}
    for entry in body["tree"]:
        path, kind, mode, oid = entry["path"], entry["type"], entry["mode"], entry["sha"]
        if not path or path in entries or not mode or not kind or not SHA.fullmatch(oid):
            return None
        entries[path] = kind, mode, oid
    return entries


async def _carries(http: httpx.AsyncClient, repo: str, number: int, merge: str,
                   count: int, head: str, deployed: Tree, differences: list[str] | None = None) -> bool:
    """Check ancestry and identity, including executable bits, symlinks and gitlinks."""
    compared = await ci_github.get(http, f"/repos/{repo}/compare/{merge}...{head}", {"per_page": 1})
    if compared["status"] not in ("ahead", "identical"):
        return False
    paths = await _changed(http, repo, number, count)
    if paths is None:
        return False
    merged = await _tree(http, repo, merge)
    if merged is None:
        return False
    changed = [p for p in paths if merged.get(p) != deployed.get(p)]
    if differences is not None and merge != head and compared["status"] == "ahead":
        differences.extend(changed)
    return not changed


async def _green(http: httpx.AsyncClient, repo: str, workflow: int, base: str,
                 failures: list[Failed], merges: list[tuple[int, str, int]],
                 review: bool = False) -> int | DeployDrift | None:
    """id прогона выкладки, который новее падений и несёт все слияния, иначе None."""
    if repo in (AIBROKER_REPO, SIM):
        run = await ci_attempts.latest_deploy(http, repo, workflow, base, failures)
    else:
        params = {"branch": base, "per_page": RECENT_RUNS, "status": "success"}
        body = await ci_github.get(http, f"/repos/{repo}/actions/workflows/{workflow}/runs", params)
        run = next((r for r in body["workflow_runs"] if is_deploy_run(repo, r)
                    and (r["id"], r["run_attempt"]) > max(failures)), None)
    if not run:
        return None
    head = str(run["head_sha"])
    if not SHA.fullmatch(head) or not await _deployed(http, repo, run):
        return None
    deployed = await _tree(http, repo, head)
    if deployed is None:
        return None
    for number, merge, count in merges:
        differences: list[str] = []
        if not await _carries(http, repo, number, merge, count, head, deployed, differences):
            if review and differences and repo == MUAI:
                # The success-only lookup above cannot rule out a later failed attempt.
                latest = await ci_attempts.latest_deploy(http, repo, workflow, base, failures)
                if not latest or any(latest.get(k) != run[k] for k in ("id", "run_attempt", "head_sha")):
                    return None
            if review and differences and repo in (AIBROKER_REPO, SIM, MUAI):
                return DeployDrift(merge, head, run["id"], run["run_attempt"], len(differences))
            return None
    return run["id"]


async def resolve(http: httpx.AsyncClient, repo: str, prs: Iterable[int],
                  failed: Iterable[Failed], workflows: Iterable[int] = (),
                  review: bool = False, source: ci_green_head.Failure | None = None) -> Resolution | DeployDrift | None:
    """workflows — уже известные из событий; пусто — берутся из самих прогонов."""
    numbers, runs = sorted(set(prs)), sorted(set(failed))
    if not numbers or not runs:
        return None
    merged: list[int] = []
    closed: list[int] = []
    heads: list[tuple[int, str]] = []
    bases: dict[str, list[tuple[int, str, int]]] = {}
    try:
        for number in numbers:
            pull = await ci_github.get(http, f"/repos/{repo}/pulls/{number}")
            if pull["state"] != "closed":
                if (source and source.repo == repo and numbers == [source.pr]
                        and runs == [(source.run_id, source.attempt)] and set(workflows) == {source.workflow}
                        and (proof := await ci_green_head.verify(http, source, pull))):
                    return Resolution(repo, (), (), green=proof)
                return None
            heads.append((number, str(pull["head"]["sha"]).lower()))
            if not pull["merged_at"]:
                closed.append(number)
                continue
            merge = str(pull["merge_commit_sha"]).lower()
            if not SHA.fullmatch(merge) or pull["base"]["ref"] != pull["base"]["repo"]["default_branch"]:
                return None
            if (source and repo == MUAI and numbers == [source.pr] and source.workflow == ci_listener.WORKFLOW
                    and runs == [(source.run_id, source.attempt)] and set(workflows) == {source.workflow}):
                proof = await ci_listener.verify(http, source, pull)
                return Resolution(repo, (number,), (), green=proof) if proof else None
            merged.append(number)
            bases.setdefault(str(pull["base"]["ref"]), []).append((number, merge, pull.get("changed_files")))
        if not merged:
            return Resolution(repo, (), tuple(closed), heads=tuple(heads))
        if repo not in receipts():
            return None
        known = set(workflows) or {(await ci_github.fetch_run(http, repo, run_id)).workflow_id
                                   for run_id, _ in runs}
        deploys: list[int] = []
        for base, merges in bases.items():
            for workflow in sorted(known):
                green = await _green(http, repo, workflow, quote(base, safe="/"), runs, merges,
                                     review and len(numbers) == len(known) == 1)
                if not isinstance(green, int):
                    return green
                deploys.append(green)
    except (KeyError, TypeError, ValueError) as e:
        raise GithubUnavailable(f"{repo}: unexpected body") from e
    return Resolution(repo, tuple(merged), tuple(closed), tuple(deploys), tuple(heads))


async def already_shipped(http: httpx.AsyncClient, run: RunFacts, prs: tuple[int, ...]) -> bool:
    """Письмо опоздало: PR уже выложен или закрыт. Не проверилось — считаем падение живым."""
    return await mail_resolution(http, run, prs) is not None


async def mail_resolution(http: httpx.AsyncClient, run: RunFacts, prs: tuple[int, ...]) -> Resolution | None:
    try:
        result = await resolve(http, run.repo, prs, ((run.run_id, run.run_attempt),), (run.workflow_id,))
        return result if isinstance(result, Resolution) else None
    except GithubRateLimited:
        raise
    except GithubUnavailable:
        return None
