"""Feed exact PR changes to the server-side Office reviewer."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from time import monotonic
from typing import Any

import httpx
from vera_shared.office.mail_intake import ci_github
from vera_shared.room import (
    qa,
    qa_broker,
    qa_checkout,
    qa_coverage,
    qa_landing,
    qa_proposal,
    qa_queue,
    qa_source,
    qa_switch,
    qa_verdict,
)
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
_wake: asyncio.Event | None = None
_MAX_DIFF = 60_000


class ReviewSourceMismatch(ValueError):
    """The submitted revision is stale or its complete diff is unavailable. `cause` is one of `qa_coverage.CAUSES`."""

    def __init__(self, reason: str, cause: str = "source") -> None:
        super().__init__(reason)
        self.cause = cause


def wake_review() -> None:
    if _wake is not None:
        _wake.set()


async def current_pull(http: httpx.AsyncClient, item: dict) -> dict:
    repo, pr, sha = item["repo"], item["pr"], item["sha"]
    if repo not in qa.REPOS or type(pr) is not int or pr < 1 or not qa.SHA.fullmatch(sha):
        raise ReviewSourceMismatch("В карточке нет точного PR и SHA.")
    source = f"/repos/zapleoceo/{repo}"
    response = await http.get(f"{source}/pulls/{pr}")
    if response.status_code == 404:
        raise ReviewSourceMismatch("PR не найден.")

    async def read(path: str, params: dict) -> Any:
        facts = await http.get(path, params=params)
        _refused(facts)
        return facts.raise_for_status().json()

    pull = await qa_landing.with_landing(read, repo, response.raise_for_status().json())
    if problem := qa_source.pull_problem(item, pull):
        raise ReviewSourceMismatch(problem)
    return pull


async def hand_in_problem(repo: str, pr: int, sha: str) -> str | None:
    """Why the reviewer would refuse this version unread: a draft or an old SHA. One request to GitHub.

    None also when GitHub does not answer: the review itself repeats the check."""
    try:
        async with ci_github.client() as http:
            response = await http.get(f"/repos/zapleoceo/{repo}/pulls/{pr}")
            pull = response.raise_for_status().json()
        head, draft, is_open = pull["head"]["sha"], pull["draft"], pull["state"] == "open"
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        log.warning("hand-in of %s#%s not checked: %s", repo, pr, type(exc).__name__)
        return None
    if head != sha:
        return (f"Сдан не последний SHA этого PR. На GitHub последний: {head}. Сдай его, а если только что "
                "отправил новый, повтори через минуту.")
    if draft and is_open:
        return "PR ещё черновик. Сними черновик (gh pr ready) и сдай этот же SHA."
    return None


async def _dropped_proposal(http: httpx.AsyncClient, item: dict, pull: dict) -> str | None:
    async def read(path: str, params: dict) -> Any:
        found = await http.get(path, params=params)
        return None if found.status_code == 404 else found.raise_for_status().json()
    return await qa_proposal.dropped_unapplied(read, f"/repos/zapleoceo/{item['repo']}", item["pr"], pull)


async def manual_proof(item, ci, approved):
    repo = item["repo"]
    if repo not in qa_source.WORKFLOWS or type(ci) is not int or ci < 1:
        raise ReviewSourceMismatch("Нужен запуск CI проверяемого проекта")
    source = f"/repos/zapleoceo/{repo}"
    run_path = f"{source}/actions/runs/{ci}"
    async with ci_github.client() as http:
        async def read(path: str, params: dict) -> dict:
            return (await http.get(path, params=params)).raise_for_status().json()

        try:
            run = await read(run_path, {})
            pull = await current_pull(http, item)
            if (run.get("id") != ci or not qa_source.own_run(item, run) or run.get("status") != "completed"
                    or run.get("conclusion") not in ("success", "failure")
                    or approved and run["conclusion"] != "success"):
                raise ReviewSourceMismatch("Нужен завершённый CI этого SHA, для принятия — успешный")
            names, dropped = [], None
            if approved:
                if pull.get("changed_files"):       # GitHub always sends the number
                    names = await _listed(http, source, {**pull, "number": item["pr"]})
                dropped = await _dropped_proposal(http, item, pull)
            if problem := qa_source.unapplied(names) or dropped:
                raise ReviewSourceMismatch(problem, "unapplied_patch")
            if approved and item.get("checkout_fallback") is True:
                return await _manual_checkout(item, run, pull, read, run_path)
        except (httpx.HTTPError, KeyError, TypeError, AttributeError, qa_coverage.Incomplete) as exc:
            raise ReviewSourceMismatch("Не удалось подтвердить версию и CI на GitHub") from exc
    proof = {"ci": ci, "sha": item["sha"], "base": pull["base"]["sha"], "ci_status": run["conclusion"]}
    tree = (run.get("head_commit") or {}).get("tree_id")
    if isinstance(tree, str) and qa.SHA.fullmatch(tree):
        proof["tree"] = tree
    return proof


async def _manual_checkout(item: dict, run: dict, pull: dict, read: qa_checkout.Read, run_path: str) -> dict:
    links = run.get("pull_requests") or []
    if (pull.get("number") != item["pr"] or not pull["head"].get("ref")
            or run.get("head_branch") != pull["head"]["ref"]
            or links and (len(links) != 1 or links[0].get("number") != item["pr"]
                          or (links[0].get("head") or {}).get("sha") != item["sha"]
                          or (links[0].get("base") or {}).get("ref", pull["base"]["ref"]) != pull["base"]["ref"])):
        raise ReviewSourceMismatch("CI не связан с этим PR")
    checkout = await qa_checkout.first_attempt(read, item, run, historical=True)
    require_base_match = not links or pull.get("merged") is not True
    if not checkout or require_base_match and checkout[0] != pull["base"]["sha"]:
        raise ReviewSourceMismatch("Не подтверждены checkout, родители и дерево проверенной попытки CI")
    again = await read(run_path, {})
    if not qa_source.own_run(item, again) or any(again.get(k) != run.get(k) for k in (
            "id", "run_attempt", "status", "conclusion", "head_branch", "pull_requests")):
        raise ReviewSourceMismatch("Попытка CI изменилась во время проверки")
    base, tree = checkout
    return {"ci": run["id"], "ci_attempt": run["run_attempt"], "ci_status": "success",
            "sha": item["sha"], "base": base, "tree": tree}


def _refused(response: httpx.Response) -> None:
    """A refusal that is a fact about this revision. Limits, outages and timeouts stay HTTPError: they wait."""
    if response.status_code == 404:
        raise ReviewSourceMismatch("Версия не найдена на GitHub, сдайте текущий SHA.", "stale_sha")
    if response.status_code in (406, 422):
        raise ReviewSourceMismatch(f"GitHub отказал в полном diff (HTTP {response.status_code}): "
                                   "изменение больше лимита GitHub.", "github_refused")


async def _listed(http: httpx.AsyncClient, source: str, pull: dict) -> list[str]:
    """All changed files, page by page, read-only. Stops at the first short page or at the GitHub cap."""
    pages: list = []
    for page in range(1, qa_coverage.PAGES + 1):
        response = await http.get(f"{source}/pulls/{pull['number']}/files",
                                  params={"per_page": qa_coverage.PAGE, "page": page})
        _refused(response)
        rows = response.raise_for_status().json()
        pages.append(rows)
        if not isinstance(rows, list) or len(rows) < qa_coverage.PAGE:
            break
    return qa_coverage.listed(pages, pull["changed_files"])


async def review_diff(http: httpx.AsyncClient, item: dict, receipt: dict | None = None) -> tuple[str, str]:
    """The exact diff of the submitted SHA against the base of its PR. Fails closed.

    `receipt`, when given, gets the coverage: SHA, base, number of files, length and digest of the diff.
    """
    pull = await current_pull(http, item)
    source, sha = f"/repos/zapleoceo/{item['repo']}", item["sha"]
    base_sha = pull["base"]["sha"]
    if problem := await _dropped_proposal(http, item, pull):
        raise ReviewSourceMismatch(problem, "unapplied_patch")
    try:
        names = await _listed(http, source, {**pull, "number": item["pr"]})
        content = bytearray()
        async with http.stream("GET", f"{source}/compare/{base_sha}...{sha}",
                               headers={"Accept": "application/vnd.github.diff"}) as diff:
            _refused(diff)
            diff.raise_for_status()
            async for chunk in diff.aiter_bytes():
                if len(content) + len(chunk) > 4 * _MAX_DIFF:
                    raise qa_coverage.Incomplete(
                        "too_long", qa_coverage.too_long(f"больше {4 * _MAX_DIFF} символов", _MAX_DIFF))
                content.extend(chunk)
        patch = content.decode("utf-8", errors="replace")
        if problem := qa_source.unapplied_in_diff(patch):
            raise ReviewSourceMismatch(problem, "unapplied_patch")
        covered = qa_coverage.coverage(patch, names, pull["changed_files"], limit=_MAX_DIFF)
    except qa_coverage.Incomplete as exc:
        raise ReviewSourceMismatch(f"{exc}.", exc.cause) from exc
    # The PR may move while the pages are read: the diff counts only if head and base are still the same.
    again = await current_pull(http, item)
    if again["base"]["sha"] != base_sha or again["changed_files"] != pull["changed_files"]:
        raise ReviewSourceMismatch("PR изменился во время чтения diff, проверка повторится.", "base_moved")
    if receipt is not None:
        receipt.update(covered, sha=sha, base=base_sha)
    return base_sha, patch


async def review_pass(cutoff=None) -> int | None:
    """Check pending revisions and return a retry delay only while work exists."""
    after = 0
    retry = None
    seen: set[str] = set()
    reservations = []
    # Cards of one batch PR share a SHA: the diff is read once per pass, every card still gets its own review.
    reads: dict[tuple[str, int, str], tuple[str, str] | ReviewSourceMismatch] = {}
    async with ci_github.client() as http:
        while items := await qa_queue.pending("main", after, review_only=True, urgent_only=cutoff is None,
                                              cutoff=cutoff, reservations=reservations):
            for item in items:
                task_id = item["task_id"]
                if task_id in seen:
                    continue
                seen.add(task_id)
                if not item["job"] and qa_switch.engine_takes(task_id, item["state"], item):
                    continue  # the engine starts reviews; here only the jobs already sent are finished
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
                        key = (item["repo"], item["pr"], item["sha"])
                        if key not in reads:
                            try:
                                reads[key] = await review_diff(http, item)
                            except ReviewSourceMismatch as exc:
                                reads[key] = exc
                        read = reads[key]
                        if isinstance(read, ReviewSourceMismatch):
                            log.info("Office review source %s for revision %s: %s", read.cause, revision, read)
                            if read.cause == "base_moved":
                                retry = retry or 45  # the submission is still current, only the read is not
                                continue
                            await qa_verdict.reject_source("main", task_id, revision, str(read))
                            continue
                        base, diff = read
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
