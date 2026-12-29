"""Что выпуску нужно от GitHub: PR, полный CI на текущей основной ветке, слияние, выкладка."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx

from vera_shared.office.auto_release.config import GITHUB_OWNER, Rule
from vera_shared.office.executors.broker_ci_github import failures
from vera_shared.office.executors.broker_pr import API
from vera_shared.room.ci_wait import CiCheck
from vera_shared.room.qa_checkout import RECEIPT, artifact_matches

log = logging.getLogger(__name__)
Row = dict[str, Any]
#: часы сервера и GitHub расходятся
SKEW = timedelta(minutes=1)
#: выкладка muai принимает доказательство не старше суток
PROOF_AGE = timedelta(hours=20)
MAX_FILES = 300
_RED = ("failure", "timed_out", "startup_failure")
_DRAFT = "mutation($id:ID!){convertPullRequestToDraft(input:{pullRequestId:$id}){pullRequest{id}}}"
_READY = "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{id}}}"


@dataclass(frozen=True)
class Outcome:
    """none: полного прогона на этой основной ветке нет."""
    state: Literal["none", "running", "green", "red", "over"]
    run: Row | None = None


@dataclass(frozen=True)
class Merge:
    state: Literal["merged", "refused", "denied"]
    sha: str | None = None
    why: str = ""


def at(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)


def _files(diff: Row) -> set[str] | None:
    """None: GitHub отдаёт не больше 300 файлов, полный список неизвестен."""
    files = diff["files"]
    return None if len(files) >= MAX_FILES else {
        name for f in files for name in (f["filename"], f.get("previous_filename")) if name}


def _apart(first: Row, second: Row) -> bool:
    one, two = _files(first), _files(second)
    return one is not None and two is not None and not one & two


def _path(rule: Rule, rest: str) -> str:
    return f"{API}/repos/{GITHUB_OWNER}/{rule.repo}/{rest}"


class GitHub:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._http = client

    async def _get(self, rule: Rule, rest: str, **params: Any) -> Any:
        return (await self._http.get(_path(rule, rest), params=params)).raise_for_status().json()

    async def pull(self, rule: Rule, number: int) -> Row:
        return await self._get(rule, f"pulls/{number}")

    async def tip(self, rule: Rule) -> str:
        """Последний коммит основной ветки. Адрес ref, а не commits/<ветка>: тот отдаёт кеш."""
        return (await self._get(rule, f"git/ref/heads/{rule.branch}"))["object"]["sha"]

    async def commit(self, rule: Rule, sha: str) -> Row:
        return await self._get(rule, f"git/commits/{sha}")

    async def _ci_runs(self, rule: Rule, sha: str) -> list[Row]:
        rows = await self._get(rule, "actions/runs", event="pull_request", head_sha=sha, per_page=100)
        return [r for r in rows["workflow_runs"]
                if r["path"] == f".github/workflows/{rule.ci}.yml" and r["head_sha"] == sha]

    async def full_ci(self, rule: Rule, sha: str, tip: str, asked: datetime | None, now: datetime) -> Outcome:
        """asked: когда выпуск сам запустил полный прогон. Красный прогон до этого мог быть коротким или на старой базе."""
        run = max(await self._ci_runs(rule, sha), key=lambda r: r["run_number"], default=None)
        if run is None:
            return Outcome("none")
        if run["status"] != "completed":
            return Outcome("running", run)
        if run["conclusion"] == "success" and now - at(run["created_at"]) < PROOF_AGE and await self._trees(
                rule, run, sha, tip):
            return Outcome("green", run)
        if run["conclusion"] in _RED and asked is not None and at(run["created_at"]) >= asked - SKEW:
            return Outcome("red", run)
        return Outcome("none", run)

    async def _trees(self, rule: Rule, run: Row, sha: str, base: str) -> set[str]:
        """Деревья, которые полный прогон проверил на слиянии этого SHA с этой базой."""
        names = [a["name"] for a in (await self._get(rule, f"actions/runs/{run['id']}/artifacts",
                                                     per_page=100))["artifacts"] if artifact_matches(a, run)]
        trees = {m[5] for name in names if (m := RECEIPT.fullmatch(name)) and m[3] == base and m[4] == sha}
        return {tree for tree in trees if rule.proof == "checkout"
                or any(name.startswith(f"tested-tree-{tree}") for name in names)}

    async def merged_as_tested(self, rule: Rule, sha: str, merge: Row) -> bool:
        """В основную ветку попало ровно то, что проверил полный CI. GitHub при слиянии сверяет только head,
        а основная ветка могла уйти вперёд между проверкой и слиянием."""
        base, tree = merge["parents"][0]["sha"], merge["tree"]["sha"]
        for run in await self._ci_runs(rule, sha):
            if run["conclusion"] == "success" and tree in await self._trees(rule, run, sha, base):
                return True
        return False

    async def start_full(self, pull: Row) -> None:
        """Новое событие PR собирает свежее слияние, SHA и заключение ОТК прежние."""
        if not pull["draft"]:
            await self._mutate(_DRAFT, pull["node_id"])
        await self._mutate(_READY, pull["node_id"])

    async def _mutate(self, query: str, node: str) -> None:
        r = (await self._http.post(f"{API}/graphql", json={"query": query, "variables": {"id": node}}))
        if errors := r.raise_for_status().json().get("errors"):
            raise ValueError(f"GitHub: {errors[0].get('type') or errors[0].get('message')}")

    async def why_red(self, rule: Rule, pull: int, run: Row) -> str:
        return await failures(self._http, CiCheck(rule.repo, pull, rule.ci, run["head_sha"]), run)

    async def merge(self, rule: Rule, number: int, sha: str) -> Merge:
        """GitHub сливает, только если последний коммит PR всё ещё `sha`."""
        r = await self._http.put(_path(rule, f"pulls/{number}/merge"), json={"sha": sha, "merge_method": "merge"})
        if r.status_code == 200:
            return Merge("merged", r.json()["sha"])
        why = str(r.json().get("message") or r.status_code)[:300]
        if r.status_code in (405, 409, 422):
            return Merge("refused", why=why)
        if r.status_code == 403 and "not accessible" in why:
            return Merge("denied", why=why)
        r.raise_for_status()
        return Merge("refused", why=why)

    async def deployed(self, rule: Rule, merge: Row) -> Outcome:
        """На проде стоит последняя успешная выкладка ветки, по ней и судим.
        green: это само слияние или более новая ветка, где файлы PR те же.
        over: слияние уже выкладывали или обогнали, но сейчас на проде файлы PR другие."""
        rows = (await self._get(rule, "actions/runs", branch=rule.branch, per_page=30))["workflow_runs"]
        # повторный запуск сохраняет номер прогона, поэтому порядок по времени старта
        runs = sorted((r for r in rows if r["path"] == f".github/workflows/{rule.deploy}.yml"
                       and r["event"] in ("push", "workflow_dispatch")), key=lambda r: at(r["run_started_at"]), reverse=True)
        sha, going = merge["sha"], None
        own = next((r for r in runs if r["head_sha"] == sha), None)
        for run in runs:
            if run["status"] != "completed":
                going = going or run
                continue
            if not await self._deploy_job(rule, run):
                continue
            if run["head_sha"] == sha:
                return Outcome("green", run)
            since = await self._get(rule, f"compare/{sha}...{run['head_sha']}", per_page=1)
            if since["status"] == "ahead":
                ours = await self._get(rule, f"compare/{merge['parents'][0]['sha']}...{sha}", per_page=1)
                return Outcome("green" if _apart(ours, since) else "over", run)
            if own and own is not run and own["status"] == "completed" and await self._deploy_job(rule, own):
                return Outcome("over", run)  # после нашей выкладки на прод вернули код без этого слияния
            break
        if going:
            return Outcome("running", going)
        return Outcome("red" if own else "none", own)

    async def _deploy_job(self, rule: Rule, run: Row) -> bool:
        if run["conclusion"] != "success":
            return False
        jobs = (await self._get(rule, f"actions/runs/{run['id']}/jobs", per_page=100))["jobs"]
        return any("deploy" in job["name"].lower() and job["conclusion"] == "success" for job in jobs)
