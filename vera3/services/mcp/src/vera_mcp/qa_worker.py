"""Feed exact PR changes to the server-side Office reviewer."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

import httpx
from vera_shared.office.mail_intake import ci_github
from vera_shared.room import qa, qa_broker
from vera_shared.room.task_errors import TaskBusy

log = logging.getLogger(__name__)
_wake: asyncio.Event | None = None
_MAX_DIFF = 60_000


class ReviewSourceMismatch(ValueError):
    """The submitted revision is stale or its complete diff is unavailable."""


def wake_review() -> None:
    if _wake is not None:
        _wake.set()


async def review_diff(http: httpx.AsyncClient, item: dict) -> tuple[str, str]:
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
    base_sha = base["sha"]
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


async def review_pass() -> int | None:
    """Check pending revisions and return a retry delay only while work exists."""
    after = 0
    retry = None
    seen: set[str] = set()
    async with ci_github.client() as http:
        while items := await qa.pending("main", after, review_only=True):
            for item in items:
                task_id = item["task_id"]
                if task_id in seen:
                    continue
                seen.add(task_id)
                revision = item["revision"]
                try:
                    if item["job"]:
                        result = await qa_broker.check("main", task_id, revision, item["ci"],
                                                       item["base"], item["tree"], "")
                    else:
                        try:
                            base, diff = await review_diff(http, item)
                        except ReviewSourceMismatch as exc:
                            await qa.reject_source("main", task_id, revision, str(exc))
                            continue
                        result = await qa_broker.check("main", task_id, revision, None, base, None, diff)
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
    return retry


async def _run(wake: asyncio.Event) -> None:
    while True:
        wake.clear()
        try:
            retry = await review_pass()
        except Exception:
            log.exception("Office review pass failed")
            retry = 30
        if retry is None:
            await wake.wait()
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), retry)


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
