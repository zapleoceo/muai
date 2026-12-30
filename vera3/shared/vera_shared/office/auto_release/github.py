"""Что выпуску нужно от GitHub: PR, его полный CI, слияние, выкладка, повтор и отмена."""
from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

import httpx

from vera_shared.office.auto_release import NAME
from vera_shared.office.auto_release.config import GITHUB_OWNER, Rule
from vera_shared.office.auto_release.outside import outside_reason
from vera_shared.office.executors.broker_ci_github import (
    changed_files,
    failures,
    skips_ci,
    skips_deploy,
)
from vera_shared.office.executors.broker_pr import API
from vera_shared.room.ci_wait import CiCheck

log = logging.getLogger(__name__)
Row = dict[str, Any]
Good = Callable[[Rule, Row], Awaitable[bool]]
Why = Callable[[Rule, Row], Awaitable[str | None]]
RED = ("failure", "timed_out", "startup_failure")
_DRAFT = "mutation($id:ID!){convertPullRequestToDraft(input:{pullRequestId:$id}){pullRequest{id}}}"
_READY = "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{id}}}"
_REVERT = ("mutation($id:ID!,$title:String!,$body:String!){revertPullRequest(input:{pullRequestId:$id,"
           "title:$title,body:$body}){revertPullRequest{number}}}")
_MERGE = re.compile(r"Merge pull request #(\d+) from \S+\s*(.*)")
#: строка в сообщении слияния. Токен сервера выпущен на учётку владельца, автор слияния на GitHub их не различает
_SIGNED = f"Слил сервер: {NAME}"
_MIGRATION = re.compile(r"(^|/)migrations/")


@dataclass(frozen=True)
class Outcome:
    """none: прогона нет. first: после последнего зелёного первым упал прогон этого слияния.
    alone: других слияний в нём не было, значит, сломало именно это. green: SHA последнего зелёного прогона.
    outside: выкладка остановилась не из-за правки, why: по какой причине."""
    state: Literal["none", "running", "green", "red", "over", "outside"]
    run: Row | None = None
    first: bool = False
    alone: bool = False
    green: str | None = None
    why: str = ""


@dataclass(frozen=True)
class Answer:
    state: Literal["done", "refused", "denied"]
    sha: str | None = None
    why: str = ""


def at(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC).replace(tzinfo=None)


def _path(rule: Rule, rest: str) -> str:
    return f"{API}/repos/{GITHUB_OWNER}/{rule.repo}/{rest}"


def _refusal(r: httpx.Response) -> Answer:
    why = str(r.json().get("message") or r.status_code)[:300]
    if r.status_code == 403 and "not accessible" in why:
        return Answer("denied", why=why)
    if r.status_code not in (403, 405, 409, 422) or "rate limit" in why.lower():
        r.raise_for_status()
    return Answer("refused", why=why)


class GitHub:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._http = client

    async def _get(self, rule: Rule, rest: str, **params: Any) -> Any:
        return (await self._http.get(_path(rule, rest), params=params)).raise_for_status().json()

    async def pull(self, rule: Rule, number: int) -> Row:
        return await self._get(rule, f"pulls/{number}")

    async def _jobs(self, rule: Rule, run: Row) -> list[Row]:
        return (await self._get(rule, f"actions/runs/{run['id']}/jobs", per_page=100))["jobs"]

    async def pull_ci(self, rule: Rule, sha: str) -> Outcome:
        """Решает последний прогон этого SHA. Успешный прогон без задания `full` ничего не решает."""
        rows = (await self._get(rule, "actions/runs", event="pull_request", head_sha=sha, per_page=100))["workflow_runs"]
        runs = sorted((r for r in rows if r["path"] == f".github/workflows/{rule.ci}.yml" and r["head_sha"] == sha),
                      key=lambda r: r["run_number"], reverse=True)
        for run in runs:
            if run["status"] != "completed":
                return Outcome("running", run)
            if run["conclusion"] != "success":
                return Outcome("red" if run["conclusion"] in RED else "none", run)
            if rule.full is None:
                return Outcome("green", run)
            full = [j for j in await self._jobs(rule, run) if j["name"].startswith(rule.full)]
            if full and all(job["conclusion"] == "success" for job in full):
                return Outcome("green", run)
        return Outcome("none", runs[0] if runs else None)

    async def start_ci(self, pull: Row) -> None:
        """Прогон запускает переход из черновика в готовые, SHA остаётся прежним."""
        if not pull["draft"]:
            await self._graphql(_DRAFT, id=pull["node_id"])
        await self._graphql(_READY, id=pull["node_id"])

    async def _graphql(self, query: str, **variables: str) -> Row:
        r = await self._http.post(f"{API}/graphql", json={"query": query, "variables": variables})
        said = r.raise_for_status().json()
        if errors := said.get("errors"):
            raise ValueError(f"GitHub: {errors[0].get('message') or errors[0].get('type')}")
        return said["data"]

    async def why_red(self, rule: Rule, pull: int, run: Row) -> str:
        return await failures(self._http, CiCheck(rule.repo, pull, rule.ci, run["head_sha"]), run)

    async def merge(self, rule: Rule, pull: Row) -> Answer:
        """GitHub сливает, только если последний коммит PR всё ещё тот, что в `pull`."""
        r = await self._http.put(_path(rule, f"pulls/{pull['number']}/merge"), json={
            "sha": pull["head"]["sha"], "merge_method": "merge", "commit_message": f"{pull['title']}\n\n{_SIGNED}"})
        return Answer("done", r.json()["sha"]) if r.status_code == 200 else _refusal(r)

    async def signed(self, rule: Rule, sha: str) -> bool:
        """Это слияние сделал сервер, а не человек."""
        return _SIGNED in (await self._get(rule, f"commits/{sha}"))["commit"]["message"].splitlines()

    async def deployed(self, rule: Rule, sha: str) -> Outcome:
        """Слияние на проде, если последняя успешная выкладка его содержит."""
        runs = [r for r in await self._master(rule) if r["path"] == f".github/workflows/{rule.deploy}.yml"
                and not self._full(rule, r)]
        return (await self._landed(rule, sha, runs, self._on_prod, self._outside))[0]

    async def checked(self, rule: Rule, sha: str) -> Outcome:
        """Полный прогон основной ветки после слияния. Один прогон может проверять несколько слияний,
        поэтому виновник известен, только если зелёным был прямой родитель этого слияния."""
        async def passed(_rule: Rule, _run: Row) -> bool:
            return True

        out, base = await self._landed(rule, sha, [r for r in await self._master(rule) if self._full(rule, r)], passed)
        if not out.first:
            return out
        parent = (await self._get(rule, f"commits/{sha}"))["parents"][0]["sha"]
        return replace(out, alone=base is not None and base["head_sha"] == parent)

    async def merged_since(self, rule: Rule, green: str, sha: str) -> list[str]:
        """Слияния PR после зелёного прогона, старые первыми."""
        since = await self._get(rule, f"compare/{green}...{sha}", per_page=250)
        found = (_MERGE.match(c["commit"]["message"]) for c in since["commits"])
        return [f"#{m[1]} {m[2]}".strip() for m in found if m]

    @staticmethod
    def _full(rule: Rule, run: Row) -> bool:
        return rule.after is not None and run["display_title"] == rule.after

    async def _master(self, rule: Rule) -> list[Row]:
        """Прогоны основной ветки, новые первыми. Повтор сохраняет номер прогона, поэтому порядок по времени старта."""
        rows = (await self._get(rule, "actions/runs", branch=rule.branch, per_page=50))["workflow_runs"]
        return sorted((r for r in rows if r["event"] in ("push", "workflow_dispatch")),
                      key=lambda r: at(r["run_started_at"]), reverse=True)

    async def _landed(self, rule: Rule, sha: str, runs: list[Row], good: Good,
                      outside: Why | None = None) -> tuple[Outcome, Row | None]:
        """Подходит успешный прогон этого слияния или более новый, который его содержит. Второе значение:
        последний успешный прогон без него.
        over: слияние отменили коммитом или вернули версию без него."""
        going, base, unpassed = None, None, []
        for run in runs:
            if run["status"] != "completed":
                going = going or run
            elif run["conclusion"] != "success":
                unpassed.append(run)
            elif await good(rule, run):
                if run["head_sha"] == sha:
                    return Outcome("green", run), None
                since = await self._get(rule, f"compare/{sha}...{run['head_sha']}", per_page=250)
                if since["status"] == "ahead":
                    undone = any(f"reverts commit {sha}" in c["commit"]["message"] for c in since["commits"])
                    return Outcome("over" if undone else "green", run), None
                if await self._was_out(rule, sha, runs, good):
                    return Outcome("over", run), None
                base = run
                break
        if going:
            return Outcome("running", going), base
        # Отмена не доказывает сбой. Но снятая проверка предыдущего слияния
        # по-прежнему мешает считать следующее слияние единственным виновником.
        failed = [r for r in unpassed if r["conclusion"] in RED]
        stopped = {r["id"]: why for r in failed if outside and (why := await outside(rule, r)) is not None}
        halted = [r for r in failed if r["id"] in stopped]
        failed = [r for r in failed if r["id"] not in stopped]
        if not await self._covers(rule, failed, sha):
            if await self._covers(rule, halted, sha):
                return Outcome("outside", halted[0], why=stopped[halted[0]["id"]]), base
            return Outcome("none", next((r for r in unpassed if r["head_sha"] == sha), None)), base
        # Повтор старого прогона стартует позже соседнего, номер у него прежний.
        red = min(failed, key=lambda r: r["run_number"])
        first = red["head_sha"] == sha
        alone = min(unpassed, key=lambda r: r["run_number"])["head_sha"] == sha
        return Outcome("red", red if first else failed[0], first=first, alone=alone,
                       green=base and base["head_sha"]), base

    async def _covers(self, rule: Rule, runs: list[Row], sha: str) -> bool:
        return any(r["head_sha"] == sha for r in runs) or bool(runs) and await self._contains(rule, runs[0], sha)

    async def _outside(self, rule: Rule, run: Row) -> str | None:
        return outside_reason(await self._jobs(rule, run))

    async def _contains(self, rule: Rule, run: Row, sha: str) -> bool:
        return (await self._get(rule, f"compare/{sha}...{run['head_sha']}", per_page=1))["status"] == "ahead"

    async def _was_out(self, rule: Rule, sha: str, runs: list[Row], good: Good) -> bool:
        own = next((r for r in runs if r["head_sha"] == sha and r["conclusion"] == "success"), None)
        return own is not None and await good(rule, own)

    async def _on_prod(self, rule: Rule, run: Row) -> bool:
        return any("deploy" in job["name"].lower() and job["conclusion"] == "success"
                   for job in await self._jobs(rule, run))

    async def retry(self, rule: Rule, run: Row) -> Answer:
        r = await self._http.post(_path(rule, f"actions/runs/{run['id']}/rerun-failed-jobs"))
        return Answer("done") if r.status_code == 201 else _refusal(r)

    async def revert(self, pull: Row, title: str, body: str) -> int:
        said = await self._graphql(_REVERT, id=pull["node_id"], title=title, body=body)
        return said["revertPullRequest"]["revertPullRequest"]["number"]

    async def find_revert(self, rule: Rule, pull: Row) -> int | None:
        """Отмена, которую GitHub уже создал, а ответ до сервера не дошёл."""
        head = f"{GITHUB_OWNER}:revert-{pull['number']}-{pull['head']['ref']}"
        found = await self._get(rule, "pulls", state="all", head=head)
        return found[0]["number"] if found else None

    async def skips_ci(self, rule: Rule, number: int) -> bool:
        return await skips_ci(self._http, rule.repo, number)

    async def why_no_deploy(self, rule: Rule, number: int) -> str | None:
        """Почему выкладки этого слияния не будет. None: будет."""
        if rule.deploy is None:
            return "автоматической выкладки в проекте нет" if rule.ci else "проверок и автоматической выкладки в проекте нет"
        return "выкладка не нужна, эти файлы её не запускают" if await skips_deploy(self._http, rule.repo, number) else None

    async def has_migration(self, rule: Rule, number: int) -> bool:
        return any([_MIGRATION.search(name) async for name in changed_files(self._http, rule.repo, number)])
