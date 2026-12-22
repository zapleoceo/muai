"""Feed exact PR changes to the server-side Office reviewer."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from time import monotonic

import httpx
from vera_shared.office.mail_intake import ci_github
from vera_shared.room import qa, qa_broker
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
_wake: asyncio.Event | None = None
_MAX_DIFF = 60_000


class ReviewSourceMismatch(ValueError):
    """The submitted revision is stale or its complete diff is unavailable."""


def wake_review() -> None:
    if _wake is not None:
        _wake.set()


async def current_pull(http: httpx.AsyncClient, item: dict) -> dict:
    repo, pr, sha = item["repo"], item["pr"], item["sha"]
    if repo not in qa.REPOS or type(pr) is not int or pr < 1 or not qa.SHA.fullmatch(sha):
        raise ReviewSourceMismatch("В карточке нет точного PR и SHA.")
    repository = f"zapleoceo/{repo}"
    source = f"/repos/{repository}"
    response = await http.get(f"{source}/pulls/{pr}")
    if response.status_code == 404:
        raise ReviewSourceMismatch("PR не найден.")
    pull = response.raise_for_status().json()
    head, base = pull["head"], pull["base"]
    if (head["sha"] != sha or pull["state"] != "open" or pull["draft"] or base["ref"] != "master"
            or (head.get("repo") or {}).get("full_name", "").lower() != repository.lower()
            or (base.get("repo") or {}).get("full_name", "").lower() != repository.lower()
            or not qa.SHA.fullmatch(base["sha"])):
        raise ReviewSourceMismatch("Сдайте текущий SHA открытого PR в master.")
    return pull


async def manual_proof(item, ci, approved):
    workflows = {"muai": "deploy", "sniffer": "quality", "AIbroker": "ci"}
    repo = item["repo"]
    if repo not in workflows or type(ci) is not int or ci < 1:
        raise ReviewSourceMismatch("Нужен запуск CI проверяемого проекта")
    async with ci_github.client() as http:
        try:
            response = await http.get(f"/repos/zapleoceo/{repo}/actions/runs/{ci}")
            run = response.raise_for_status().json()
            pull = await current_pull(http, item)
        except (httpx.HTTPError, KeyError, TypeError) as exc:
            raise ReviewSourceMismatch("Не удалось подтвердить версию и CI на GitHub") from exc
    repository = f"zapleoceo/{repo}".lower()
    if (run.get("id") != ci or run.get("head_sha") != item["sha"]
            or (run.get("head_repository") or {}).get("full_name", "").lower() != repository
            or run.get("path") != f".github/workflows/{workflows[repo]}.yml"
            or run.get("event") != "pull_request" or run.get("status") != "completed"
            or run.get("conclusion") not in ("success", "failure")
            or approved and run["conclusion"] != "success"):
        raise ReviewSourceMismatch("Нужен завершённый CI этого SHA, для принятия — успешный")
    return {"ci": ci, "sha": item["sha"], "base": pull["base"]["sha"], "ci_status": run["conclusion"]}


async def review_diff(http: httpx.AsyncClient, item: dict) -> tuple[str, str]:
    pull = await current_pull(http, item)
    source, sha = f"/repos/zapleoceo/{item['repo']}", item["sha"]
    base_sha = pull["base"]["sha"]
    content = bytearray()
    async with http.stream("GET", f"{source}/compare/{base_sha}...{sha}",
                           headers={"Accept": "application/vnd.github.diff"}) as diff:
        diff.raise_for_status()
        async for chunk in diff.aiter_bytes():
            if len(content) + len(chunk) > 4 * _MAX_DIFF:
                raise ReviewSourceMismatch("Полный diff не помещается в один логический обзор.")
            content.extend(chunk)
    patch = content.decode("utf-8", errors="replace")
    if (not patch.strip() or len(patch) > _MAX_DIFF or "\nBinary files " in patch
            or "\nGIT binary patch" in patch or
            sum(line.startswith("diff --git ") for line in patch.splitlines()) != pull["changed_files"]):
        raise ReviewSourceMismatch("GitHub не вернул полный текст изменений для указанной версии.")
    return base_sha, patch


async def review_pass(cutoff=None) -> int | None:
    """Check pending revisions and return a retry delay only while work exists."""
    after = 0
    retry = None
    seen: set[str] = set()
    reservations = []
    async with ci_github.client() as http:
        while items := await qa.pending("main", after, review_only=True, urgent_only=cutoff is None,
                                        cutoff=cutoff, reservations=reservations):
            for item in items:
                task_id = item["task_id"]
                if task_id in seen:
                    continue
                seen.add(task_id)
                revision = item["revision"]
                try:
                    async def verify(data):
                        try:
                            pull = await current_pull(http, data)
                        except ReviewSourceMismatch:
                            return False
                        return pull["base"]["sha"] == data["base"]

                    if item["job"]:
                        result = await qa_broker.check("main", task_id, revision, item["ci"],
                                                       item["base"], item["tree"], "", verify=verify)
                    else:
                        try:
                            base, diff = await review_diff(http, item)
                        except ReviewSourceMismatch as exc:
                            await qa.reject_source("main", task_id, revision, str(exc))
                            continue
                        result = await qa_broker.check("main", task_id, revision, None, base, None, diff, verify=verify)
                    if result["status"] == "qa_running":
                        retry = 5
                except (httpx.HTTPError, KeyError, TypeError, ValueError):
                    log.warning("Office review source unavailable for revision %s", revision)
                    retry = retry or 45
                except TaskBusy:
                    retry = retry or 15
            if len(items) < 30:
                break
            after = items[-1]["revision"]
    if reservations:
        expiry = max(1, int((min(reservations) - utc_naive_now()).total_seconds()) + 1)
        return min(expiry, retry) if retry else expiry
    return retry


async def _run(wake: asyncio.Event) -> None:
    # Catch the last missed batch after a restart without pulling this hour's submissions forward.
    boundary = utc_naive_now().replace(minute=0, second=0, microsecond=0)
    cutoff = None
    batch_retry = None
    while True:
        wake.clear()
        now = utc_naive_now()
        if now >= boundary:
            boundary = qa.next_hour(now)
            cutoff = now.replace(minute=0, second=0, microsecond=0)
            batch_retry = None
        batch = cutoff is not None and (batch_retry is None or monotonic() >= batch_retry)
        try:
            retry = await review_pass(cutoff if batch else None)
        except Exception:
            log.exception("Office review pass failed")
            retry = 30
        if batch:
            batch_retry = monotonic() + retry if retry is not None else None
            if batch_retry is None:
                cutoff = None
        delay = (boundary - utc_naive_now()).total_seconds()
        if retry is not None:
            delay = min(delay, retry)
        # An urgent wake cannot consume a pending retry of the previous hourly batch.
        if batch_retry is not None:
            delay = min(delay, batch_retry - monotonic())
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(wake.wait(), max(0, delay))


@contextlib.asynccontextmanager
async def review_running() -> AsyncIterator[None]:
    global _wake
    wake = asyncio.Event()
    _wake = wake
    task = asyncio.create_task(_run(wake), name="office-code-review")
    try:
        yield
    finally:
        _wake = None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
