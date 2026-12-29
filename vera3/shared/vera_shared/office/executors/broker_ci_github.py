"""Что GitHub говорит о CI сданного PR: итог на SHA, упавшие тесты, вливание master в ветку."""
from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from vera_shared.office.auto_release.config import RULES
from vera_shared.office.executors.broker_pr import API, _number, github_repos
from vera_shared.redact_view import redact_view
from vera_shared.room import qa_source
from vera_shared.room.ci_wait import OWNER, CiCheck
from vera_shared.room.github_review import PUBLISHED, last_decision

log = logging.getLogger(__name__)
Row = dict[str, Any]

#: проверка CI исходного PR
CHECK = "test"
#: снятый прогон ничего не говорит о коде: очередь CI общая, пачка снимает одиночные прогоны
NO_VERDICT = frozenset({None, "cancelled", "skipped", "stale", "neutral", "action_required"})
_FAILED = ("failure", "timed_out")
LOGS, NAMES, TAIL_LINES, REPORT_MAX = 3, 15, 30, 1_900
_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ", re.MULTILINE)
_COLOR = re.compile(r"\x1b\[[0-9;]*m")
_TEST = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)
_SUMMARY, _END = "short test summary info", "##[error]Process completed"


@dataclass(frozen=True)
class CiState:
    """pending — судить не по чему: прогона нет, он идёт или снят. green без run — файлы PR не запускают CI."""
    outcome: Literal["green", "red", "pending", "moved", "closed", "draft"]
    head_sha: str
    run: Row | None = None


def full_ci(project: str, pr_url: str | None, sha: str | None) -> CiCheck | None:
    """Проверка, которую ждёт сданный PR. Её итог может относиться к короткому прогону."""
    repo = github_repos().get(project) or ""
    owner, _, name = repo.partition("/")
    number = _number(pr_url, repo)
    if owner != OWNER or name not in qa_source.WORKFLOWS or number is None or not sha:
        return None
    return CiCheck(name, number, CHECK, sha.lower())


async def _json(client: httpx.AsyncClient, path: str, **params: Any) -> Any:
    return (await client.get(f"{API}/repos/{OWNER}/{path}", params=params)).raise_for_status().json()


async def changed_files(client: httpx.AsyncClient, repo: str, number: int) -> AsyncIterator[str]:
    """Файлы PR. У переименованного важно и прежнее имя: оно тоже запускает CI."""
    for page in range(1, 31):  # GitHub отдаёт не больше 3000 файлов
        files = await _json(client, f"{repo}/pulls/{number}/files", per_page=100, page=page)
        for file in files:
            yield file["filename"]
            if before := file.get("previous_filename"):
                yield before
        if len(files) < 100:
            break


async def skips_deploy(client: httpx.AsyncClient, repo: str, number: int) -> bool:
    rule = RULES.get(repo)
    if rule is None or rule.paths is None:
        return False
    names = [name async for name in changed_files(client, repo, number)]
    return bool(names) and rule.skips_deploy(names)


async def skips_ci(client: httpx.AsyncClient, repo: str, number: int) -> bool:
    """CI у этого PR не будет: файлы, которые запускают выкладку, запускают и его."""
    rule = RULES.get(repo)
    return bool(rule and rule.ci_paths) and await skips_deploy(client, repo, number)


async def ci_state(client: httpx.AsyncClient, on: CiCheck, *, exact_pr: bool = False) -> CiState:
    pull = await _json(client, f"{on.repo}/pulls/{on.pr}")
    head = str(pull["head"]["sha"])
    if pull["state"] != "open":
        return CiState("closed", head)
    if pull.get("draft"):
        return CiState("draft", head)
    if head != on.head_sha:
        return CiState("moved", head)
    item = {"repo": on.repo, "sha": head}
    runs = [run for run in (await _json(client, f"{on.repo}/actions/runs", event="pull_request", head_sha=head,
                                        per_page=100))["workflow_runs"] if qa_source.own_run(item, run)]
    if not runs and await skips_ci(client, on.repo, on.pr):
        return CiState("green", head)
    if exact_pr:
        submitted = {**item, "pr": on.pr}
        base = (pull.get("base") or {}).get("sha")
        linked = qa_source.latest_linked_run(submitted, runs)
        if not base or linked is None or not qa_source.own_run({**submitted, "review_base": base}, linked):
            return CiState("pending", head)
        runs = [linked]
    judged = [run for run in runs if run["conclusion"] not in NO_VERDICT]
    if any(run["status"] != "completed" for run in runs) or not judged:
        return CiState("pending", head)
    last = qa_source.latest_run(item, judged)
    return CiState("green" if last and last["conclusion"] == "success" else "red", head, last)


def _tail(text: str) -> str:
    """Сводка pytest, а у других проверок — последние строки до выхода."""
    lines = _COLOR.sub("", _STAMP.sub("", text)).partition(_END)[0].splitlines()
    summary = next((i for i in range(len(lines) - 1, -1, -1) if _SUMMARY in lines[i]), None)
    return "\n".join(lines[summary + 1:] if summary is not None else lines[-TAIL_LINES:]).strip()


async def _log(client: httpx.AsyncClient, repo: str, job: Row) -> str:
    try:
        r = await client.get(f"{API}/repos/{OWNER}/{repo}/actions/jobs/{job['id']}/logs", follow_redirects=True)
        return redact_view(_tail(r.raise_for_status().text))
    except httpx.HTTPError as exc:  # имена заданий известны и без журнала
        log.warning("CI log of %s not read: %s", repo, type(exc).__name__)
        return ""


def _report(jobs: Iterable[str], logs: dict[str, str]) -> str:
    tests = list(dict.fromkeys(name for text in logs.values() for name in _TEST.findall(text)))
    lines = [f"Упавшие задания: {', '.join(jobs)}"]
    if tests:
        more = len(tests) - NAMES
        lines.append("Упавшие тесты: " + ", ".join(tests[:NAMES]) + (f" и ещё {more}" if more > 0 else ""))
    head = "\n".join(lines)[:REPORT_MAX // 2]
    kept = [f"Журнал «{name}»:\n{text}" for name, text in logs.items() if text]
    share = (REPORT_MAX - len(head)) // max(len(kept), 1) - 1
    return "\n".join([head, *(part[:share] for part in kept)])


async def failures(client: httpx.AsyncClient, on: CiCheck, run: Row) -> str:
    """Упавшие задания и тесты с коротким концом журнала. Секреты скрыты до обрезки."""
    jobs = (await _json(client, f"{on.repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs",
                        per_page=100))["jobs"]
    red = [job for job in jobs if job["conclusion"] in _FAILED]
    logs = {str(job["name"]): await _log(client, on.repo, job) for job in red[:LOGS]}
    return _report([str(job["name"]) for job in red] or ["не названы"], logs)


class ReviewHistoryIncomplete(ValueError):
    """The last decision cannot be determined from the pages GitHub returned."""


async def review_decision(
    client: httpx.AsyncClient, repo: str, number: int, sha: str,
) -> tuple[str, str]:
    """Последнее решение доверенного проверяющего на точном SHA, если прочитана вся история."""
    reviews: list[Row] = []
    for page in range(1, 6):
        rows = await _json(client, f"{repo}/pulls/{number}/reviews", per_page=100, page=page)
        if not isinstance(rows, list) or any(
            not isinstance(row, dict)
            or not isinstance(row.get("state"), str)
            or (row["state"] in PUBLISHED and (
                not all(isinstance(row.get(key), str) for key in ("commit_id", "author_association"))
                or (row.get("body") is not None and not isinstance(row["body"], str))
            ))
            for row in rows
        ):
            raise ReviewHistoryIncomplete("invalid GitHub review history")
        reviews.extend(rows)
        if len(rows) < 100:
            return last_decision(reviews, sha)
    raise ReviewHistoryIncomplete("GitHub review history exceeds the page budget")


async def block_remarks(client: httpx.AsyncClient, repo: str, number: int, sha: str) -> str | None:
    """Текст отзыва GitHub, который остановил этот SHA. None: последнее решение не BLOCK. Секреты скрыты."""
    try:
        decision, text = await review_decision(client, repo, number, sha)
    except ReviewHistoryIncomplete:
        return None
    if decision != "block":
        return None
    pull = await _json(client, f"{repo}/pulls/{number}")
    if pull["state"] != "open" or pull.get("draft") or pull["head"]["sha"] != sha:
        return None
    return redact_view(text) or "Причина в отзыве не указана"


def _passing(r: httpx.Response) -> bool:
    """Отказ, который пройдёт сам: сбой GitHub или предел запросов. 403 бывает и пределом, и нехваткой права."""
    return r.status_code == 429 or r.status_code >= 500 or (r.status_code == 403 and (
        "retry-after" in r.headers or r.headers.get("x-ratelimit-remaining") == "0"
        or "rate limit" in r.text.lower()))


async def merge_master(client: httpx.AsyncClient, on: CiCheck) -> Literal["started", "current", "conflict", "denied"]:
    """Просит GitHub влить основную ветку в ветку PR: новый коммит появляется чуть позже.
    Отказ, который пройдёт сам, — httpx.HTTPError."""
    r = await client.put(f"{API}/repos/{OWNER}/{on.repo}/pulls/{on.pr}/update-branch",
                         json={"expected_head_sha": on.head_sha})
    if r.status_code == 202:
        return "started"
    if r.status_code == 422 and "conflict" in r.text.lower():
        return "conflict"
    if r.status_code == 422:  # без конфликта — в основной ветке нет ничего нового
        return "current"
    if _passing(r):
        r.raise_for_status()
    log.warning("master is not merged into %s#%s: %s", on.repo, on.pr, r.status_code)
    return "denied"
