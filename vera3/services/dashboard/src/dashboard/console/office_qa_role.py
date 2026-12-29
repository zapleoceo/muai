"""ОТК as an engine role: takes submissions with a green CI, asks the model, writes the verdict to the card.

`prepare` and `apply` may repeat and write nothing: the card changes only in `intake` and in `Done.effect`.
`ROLE` is registered in `dashboard.background` and works with OFFICE_QA_ENGINE=1, or with `task_id@sha` for one submission.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from vera_shared.llm.subscription_route import PROVIDERS
from vera_shared.room import (
    qa,
    qa_broker,
    qa_queue,
    qa_source,
    qa_switch,
    qa_take,
    qa_verdict,
    review_follow,
)
from vera_shared.room.task_errors import TaskBusy

from dashboard.console import office_qa as review
from dashboard.console import office_qa_github as github
from dashboard.console import office_qa_visual as visual
from dashboard.console import studio_broker
from dashboard.console.department import roles, store
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
Row = dict[str, Any]
ID = "otk"
ROOM = "main"
POLL_S = 300
RED = ("failure", "timed_out", "startup_failure")
STUCK = {"muai": timedelta(minutes=90)}  # the CI of muai normally ends within an hour
FAILURES = 6  # repeats in a row, about a quarter of an hour with the pauses of the engine
MOVED = "В PR появился новый коммит, проверяется последний SHA"
ENDED = ("done", "failed", "cancelled")
_next_poll: dict[str, float] = {}
_turn = 0


async def _waiting() -> list[Row]:
    """Submissions no reviewer works on: new ones, expired manual reservations, starts the MCP worker lost."""
    items: list[Row] = []
    after = 0
    while page := await qa_queue.pending(ROOM, after, review_only=True, recover_checkout=True):
        items += [{**item, "room": ROOM} for item in page if not item["job"] and qa_switch.engine_takes(item["task_id"], item["state"], item)]
        after = page[-1]["revision"]
        if len(page) < 30:
            break
    return items


def _named(row: Row) -> bool:
    """In a trial a saved event of any other submission is not continued, sent again or cancelled."""
    item = row["data"]["payload"]
    return qa_switch.engine_owns(item["task_id"], item["sha"])


async def _finish(item: Row, revision: int, approved: bool | None, reason: str, evidence: Row | None = None) -> None:
    async with st._use() as db:
        await qa_verdict.finish(item["room"], item["task_id"], revision, approved, reason, evidence=evidence, session=db)


def _ci_span(run: Row) -> list[str] | None:
    """GitHub updates a finished run for the last time when it ends. Without both moments the time is unknown."""
    began, ended = run.get("run_started_at"), run.get("updated_at")
    return [began, ended] if began and ended else None


async def _begin(item: Row, pull: Row, run: Row) -> None:
    """Put the event and mark the card in one transaction, so nobody else starts the same submission."""
    key, payload = review.event(item)
    proof = (run["id"], pull["base"]["sha"], run["tested_tree"])
    ci_span = _ci_span(run)
    recovery = (proof[0], run["run_attempt"], proof[1], proof[2]) if item.get("checkout_recovery") else None
    async with st.atomic(), st._use() as db:
        await qa._server(db, item["room"], item["task_id"], item["revision"], recovered=recovery)
        prior = None if pull.get("merged") else await qa_queue.prior_verdict(
            item["room"], item["task_id"], item["repo"], item["sha"], item["developer"],
            pr=item["pr"], base=proof[1], tree=proof[2], ci=proof[0], ci_attempt=run["run_attempt"], session=db)
        if prior:
            revision, _, _ = await qa_take.start(item["room"], item["task_id"], item["revision"], *proof, run=key,
                                              session=db, ci_span=ci_span, ci_attempt=run["run_attempt"],
                                              recover_checkout=bool(item.get("checkout_recovery")))
            evidence = {k: prior[k] for k in ("reviewed_by", "carried_from", "reviewer_instance")} | {"ci_status": "success"}
            await _finish(item, revision, prior["approved"], prior["reason"], evidence)
            return
        event_key = f"{key}:{item['revision']}" if item.get("checkout_recovery") else key
        row = await roles.enqueue(ID, "office", "review", event_key, payload)
        if row["state"] in ENDED and event_key == key:
            # The first event of this SHA ended without a verdict, or its reviewer now holds the card.
            row = await roles.enqueue(ID, "office", "review", f"{key}:{item['revision']}", payload)
        await qa_take.start(item["room"], item["task_id"], item["revision"], *proof, run=row["id"], session=db,
                            ci_span=ci_span, ci_attempt=run["run_attempt"],
                            recover_checkout=bool(item.get("checkout_recovery")))


async def _resume(item: Row) -> bool:
    """A review the engine already performs. If its event ended without a verdict, another model gets it once."""
    if item["state"] != "qa_running" or not (event := item["run"] and await store.find(item["run"])):
        return False
    if event["state"] in ENDED:
        reason = event.get("error") or "Проверка остановлена без заключения"
        async with st.atomic():
            if event["state"] == "failed" and _first(event["data"]["payload"]):
                await _second(event, item["revision"], reason)
            else:
                await _finish(item, item["revision"], None, reason)
    return True


def _first(item: Row) -> bool:
    """A failure of this attempt gives the review to another model. A trial of one submission stays one attempt."""
    return qa_switch.engine_on() and not item.get("second")


async def _second(event: Row, revision: int, reason: str) -> None:
    """Join the caller's transaction: a new event without the model that has just failed."""
    item, call = event["data"]["payload"], await store.last_call(event["id"])
    chosen = (((call or {}).get("reply") or {}).get("route") or {}).get("chosen") or {}
    payload = {**item, "second": True, "avoid": chosen.get("provider")}
    row = await roles.enqueue(ID, "office", "review", f"{event['id']}:second", payload)
    async with st._use() as db:
        await review_follow.hand_over(item["room"], item["task_id"], revision, row["id"],
                                      f"ОТК: вторая попытка другой моделью. {reason}", session=db)


def _hangs(repo: str, run: Row) -> bool:
    started = datetime.fromisoformat(run.get("run_started_at") or run["created_at"])
    return repo in STUCK and datetime.now(UTC) - started > STUCK[repo]


def _landed_run(item: Row, pull: Row, runs: list[Row], prior: Row) -> Row | None:
    """The newest applicable run must still be the exact successful attempt in the verdict."""
    run = qa_source.latest_run(item, runs)
    if (not run or run["id"] != prior["ci"] or run.get("run_attempt") != prior["ci_attempt"]
            or run["status"] != "completed"
            or run["conclusion"] != "success"):
        return None
    links = run.get("pull_requests") or []
    if links:
        matching = [p for p in links if p.get("number") == item["pr"]
                    and (p.get("head") or {}).get("sha") == item["sha"]
                    and qa.SHA.fullmatch(str((p.get("base") or {}).get("sha") or ""))
                    and (p.get("base") or {}).get("ref", pull["base"]["ref"]) == pull["base"]["ref"]]
        if len(matching) != 1:
            return None
    return run


async def _restore_landed(item: Row, pull: Row, runs: list[Row]) -> bool:
    """Reuse an independent, already accepted landed revision using its historical CI evidence.

    GitHub's current base of a merged PR may have moved. Never infer a checkout from
    that mutable field, and never carry a review of different code.
    """
    if pull.get("number") != item["pr"] or item.get("developer") == qa.WORKER:
        return False
    prior = await qa_queue.prior_landed_pass(item["room"], item["task_id"], item["repo"], item["pr"], item["sha"])
    if not prior or not (run := _landed_run(item, pull, runs, prior)):
        return False
    # The link base SHA is mutable/stale. The prior proof must match the immutable
    # checkout parents and tree, and that same tree must have actually landed.
    base, tree = prior["base"], prior["tree"]
    if ((base, tree) != await github.checkout_proof(item, run, historical=True)
            or tree != await github.landed_tree(item["repo"], pull)):
        return False
    # The receipt lookup may have overlapped a rerun, another CI run, or a revert.
    try:
        current_pull = await github.pull(item["repo"], item["pr"])
        current_runs = await github.runs_of(item["repo"], item["sha"])
    except github.Missing:
        return False
    if (current_pull.get("number") != item["pr"] or current_pull.get("merged") is not True
            or current_pull.get("merge_commit_sha") != pull["merge_commit_sha"]
            or qa_source.pull_problem(item, current_pull)
            or not (run := _landed_run(item, current_pull, current_runs, prior))):
        return False
    key, _ = review.event(item)
    recovery = (run["id"], run["run_attempt"], base, tree) if item.get("checkout_recovery") else None
    async with st.atomic(), st._use() as db:
        await qa._server(db, item["room"], item["task_id"], item["revision"], recovered=recovery)
        # GitHub reads were outside the transaction; a reviewer could have worked
        # on the card meanwhile. Re-read the exact verdict and authors under lock.
        confirmed = await qa_queue.prior_landed_pass(item["room"], item["task_id"], item["repo"], item["pr"],
                                                     item["sha"], session=db)
        if confirmed != prior:
            return False
        evidence = {k: confirmed[k] for k in ("reviewed_by", "carried_from", "reviewer_instance", "coverage", "policy")
                    if confirmed[k] is not None} | {"ci_status": "success", "landed_merge": pull["merge_commit_sha"]}
        revision, _, _ = await qa_take.start(item["room"], item["task_id"], item["revision"],
                                            run["id"], base, tree, run=key, session=db, ci_span=_ci_span(run),
                                            ci_attempt=run["run_attempt"], recover_checkout=bool(item.get("checkout_recovery")))
        await _finish(item, revision, True, prior["reason"], evidence)
    return True


def _run_of(item: Row, pull: Row, runs: list[Row]) -> Row | None:
    return qa_source.latest_linked_run(item, runs) or qa_source.landed_run(item, pull, runs)


async def _tested(item: Row, pull: Row, run: Row) -> tuple[str, str] | None:
    """Base and tree this CI attempt really checked out.

    The tip of the branch may have moved since: the release runs the full CI on its own tree."""
    proof = await github.checkout_proof(item, run, historical=True)
    base = pull["base"]
    if not proof or proof[0] != base["sha"] and not await github.on_branch(item["repo"], proof[0], base["ref"]):
        return None
    return proof


def _at(pull: Row, base: str) -> Row:
    """The pull request against the base its CI has tested."""
    return {**pull, "base": {**pull["base"], "sha": base}}


def _verified_run(item: Row, pull: Row, run: Row, tree: str) -> Row:
    # GitHub drops or ages the link of a run. The checkout receipt has proven both ends of this one.
    link = {"number": item["pr"], "head": {"sha": item["sha"]}, "base": {"sha": pull["base"]["sha"]}}
    return {**run, "pull_requests": [link], "tested_tree": tree}


async def _take(item: Row, runs: list[Row]) -> None:
    try:
        pull = await github.pull(item["repo"], item["pr"])
    except github.Missing:
        if item.get("checkout_recovery"):
            return
        await qa_verdict.reject_source(item["room"], item["task_id"], item["revision"], "PR не найден.")
        return
    run = _run_of(item, pull, runs)
    head = qa_source.moved_head(item, pull)
    if head and item["developer"] != qa.WORKER:
        await review_follow.again(item["room"], item["task_id"], item["revision"], MOVED, sha=head)
        return
    problem = ("Автор не проверяет свою работу" if item["developer"] == qa.WORKER
               else qa_source.pull_problem(item, pull))
    if problem:
        if item.get("checkout_recovery"):
            return
        await qa_verdict.reject_source(item["room"], item["task_id"], item["revision"], problem)
        return
    if pull.get("merged"):
        if await _restore_landed(item, pull, runs):
            return
        if run is None:
            if not item.get("checkout_recovery"):
                await qa_verdict.missing_checkout(item["room"], item["task_id"], item["revision"], pull["base"]["sha"])
            return
    if run is None:
        return
    if run["status"] != "completed":
        if not item.get("checkout_recovery") and _hangs(item["repo"], run):
            await qa_verdict.note_ci(item["room"], item["task_id"], item["revision"], run["id"],
                                     "Проверка не завершилась за 90 минут", stuck=True)
        return
    if run["conclusion"] in RED and not item.get("checkout_recovery"):
        await qa_verdict.note_ci(item["room"], item["task_id"], item["revision"], run["id"], f"Сейчас {run['conclusion']}")
    if run["conclusion"] != "success":
        return
    proof = await _tested(item, pull, run)
    if not proof:
        if pull["draft"] or await github.preview_checkout(item["repo"], run):
            return  # green short run, still waiting for the real proof
        if item.get("checkout_recovery"):
            return
        await qa_verdict.missing_checkout(item["room"], item["task_id"], item["revision"], pull["base"]["sha"])
        return
    base, tree = proof
    pull = _at(pull, base)
    verified = _verified_run(item, pull, run, tree)
    state, _ = review.readiness(item, pull, [verified])
    if state == "go":
        if item.get("checkout_recovery") and (run["id"], run["run_attempt"], base, tree) == tuple(
                item.get(k) for k in ("ci", "ci_attempt", "base", "tree")):
            return
        await _begin(item, pull, verified)


async def _poll(repo: str, items: list[Row]) -> None:
    global _turn
    runs = await github.recent_runs(repo)
    # Workflow lists can omit PR links even for the newest run. Hydrate one SHA per poll.
    missing = []
    for item in items:
        latest = qa_source.latest_run(item, runs)
        if not latest or not any(p.get("number") == item["pr"] and (p.get("head") or {}).get("sha") == item["sha"]
                                 for p in latest.get("pull_requests") or []):
            missing.append(item["sha"])
    if missing:
        _turn += 1
        sha = missing[_turn % len(missing)]
        runs = [r for r in runs if r["head_sha"] != sha] + await github.runs_of(repo, sha)
        items = [i for i in items if i["sha"] == sha or i["sha"] not in missing]
    for item in items:
        try:
            await _take(item, runs)
        except TaskBusy:
            log.info("ОТК: карточка по событию %s сейчас недоступна", item["revision"])


async def intake() -> None:
    """Called on every tick. GitHub is asked only when a submission waits, once in five minutes per repository."""
    if not qa_switch.engine_works():
        return
    waiting: dict[str, list[Row]] = {}
    for item in await _waiting():
        try:
            if not await _resume(item):
                waiting.setdefault(item["repo"], []).append(item)
        except TaskBusy:
            continue
    for repo, items in waiting.items():
        if time.monotonic() < _next_poll.get(repo, 0):
            continue
        _next_poll[repo] = time.monotonic() + POLL_S
        try:
            await _poll(repo, items)
        except github.Later as exc:
            _next_poll[repo] = time.monotonic() + max(exc.seconds, POLL_S)
            log.warning("ОТК: %s, следующий опрос %s через %d с", exc.reason, repo, max(exc.seconds, POLL_S))


def _manual(item: Row, revision: int, reason: str, *, checkout=False) -> roles.Fail:
    """No verdict: the event fails with its reason and a person takes the card in the same transaction."""
    async def effect() -> None:
        await _finish(item, revision, None, reason, {"checkout_fallback": True} if checkout else None)
    return roles.Fail(reason, effect)


def _refuse(item: Row, revision: int, reason: str) -> roles.Done:
    async def effect() -> None:
        async with st._use() as db:
            await qa_verdict.reject_source(item["room"], item["task_id"], revision, reason, session=db)
    return roles.Done(reason, effect)


def _stop(item: Row, revision: int, pull: Row) -> roles.Done | None:
    """Why this revision is not reviewed any more. A newer SHA of the same PR takes its place."""
    if head := qa_source.moved_head(item, pull):
        return _restart(item, revision, MOVED, sha=head)
    problem = qa_source.pull_problem(item, pull)
    return _refuse(item, revision, problem) if problem else None


def _restart(item: Row, revision: int, reason: str, *, sha: str | None = None) -> roles.Done:
    async def effect() -> None:
        async with st._use() as db:
            await review_follow.again(item["room"], item["task_id"], revision, reason, sha=sha, session=db)
    return roles.Done(reason, effect)


def _failed(row: Row, item: Row, revision: int, reason: str) -> roles.Fail:
    """The first failure gives the review to another model, the second one to a person."""
    if not _first(item):
        return _manual(item, revision, reason)

    async def effect() -> None:
        await _second(row, revision, reason)
    return roles.Fail(reason, effect)


Step = Callable[[Row, Row, int, Row, str], Awaitable[Any]]


async def _with_card(row: Row, step: Step) -> Any:
    """Run a step against the current state of the card. Outages wait: they are never a verdict."""
    item = row["data"]["payload"]
    try:
        current = await qa_take.running(item["room"], item["task_id"], row["id"])
        if current is None:
            return roles.Done("Сдача больше не ждёт этой проверки")
        revision, data, goal = current
        if row.get("failures", 0) >= FAILURES:
            return _failed(row, item, revision, f"Проверка не удалась {row['failures']} раз подряд: {row.get('error')}")
        try:
            return await step(row, item | {"developer": data["developer"]}, revision, data, goal)
        except (github.Missing, review.Incomplete) as exc:
            return _manual(item, revision, f"Полный текст изменения недоступен: {exc}")
    except TaskBusy as exc:
        return roles.Wait(str(exc))
    except github.Later as exc:
        return roles.Wait(exc.reason, exc.seconds)


async def _ask(row: Row, item: Row, revision: int, data: Row, goal: str) -> Any:
    policy = await qa_broker.policy_for(data["project"])
    if not policy.allowed:
        return _manual(item, revision, "Для проекта не настроены правила ОТК")
    memo = row.get("memo") or {}
    if not memo.get("digest"):
        pull = await github.pull(item["repo"], item["pr"])
        if stop := _stop(item, revision, pull):
            return stop
        pull = _at(pull, data["base"])
        run = {"id": data["ci"], "head_commit": {"tree_id": data["tree"]}}
        text = await github.diff(item["repo"], pull["base"]["sha"], item["sha"])
        memo = review.begin(item, pull, run, text)
        memo["policy"] = policy.receipt
        if problem := await github.dropped_proposal(item["repo"], item["pr"], pull):
            return _refuse(item, revision, problem)
        if pull["state"] == "open" and (rule := visual.reason(text, pull["changed_files"])):
            verdict = await _by_rule(item, revision, data, memo, rule)
            if verdict is not None:
                return verdict
    else:
        text = await github.diff(item["repo"], memo["base"], item["sha"])
    if problem := qa_source.unapplied_in_diff(text):
        return _refuse(item, revision, problem)
    request = review.request(memo, text, goal, policy.prompt)
    return replace(request, models=await _others(item.get("avoid"))) if item.get("second") else request


async def _others(avoid: str | None) -> tuple[str, ...]:
    """Subscription models for the second attempt. The Broker runs those of them that are in the queue."""
    names = [m["id"] for m in await studio_broker.models()
             if m["eligible"] and m.get("owned_by") in PROVIDERS and m["owned_by"] != avoid]
    return tuple(names[:16]) if avoid else ()


async def _build(item: Row, revision: int, data: Row, memo: Row) -> tuple[Any, Row, list[Row]]:
    """(refusal, pull, runs): right before a verdict the PR and the CI that has tested it must be unchanged."""
    runs = await github.runs_of(item["repo"], item["sha"])
    # The pull request is read after the runs: a merge drops the link of a run.
    before = await github.pull(item["repo"], item["pr"])
    current = _run_of(item, before, runs)
    green = current is not None and current["status"] == "completed" and current["conclusion"] == "success"
    same = green and (current["id"], current.get("run_attempt")) == (memo["ci"], data.get("ci_attempt"))
    proof = await github.checkout_proof(item, current, historical=True) if same else None
    if proof and not current.get("pull_requests"):  # without the link a newer run has to be looked for again
        latest = _run_of(item, before, await github.runs_of(item["repo"], item["sha"]))
        green = latest is not None and all(latest.get(k) == current.get(k) for k in ("id", "run_attempt", "status"))
    # A merge can land while checkout evidence is being read. Read the authoritative PR last.
    pull = await github.pull(item["repo"], item["pr"])
    if stop := _stop(item, revision, pull):
        return stop, pull, []
    if pull.get("merged") and not current:
        return _manual(item, revision, "PR слит во время проверки, сверьте checkout в логах CI", checkout=True), pull, []
    if not green:
        return roles.Wait("CI этого SHA ещё не завершён успешно", POLL_S), pull, []
    if not same:
        return _restart(item, revision, "Прошёл новый запуск CI, проверка начата по нему"), pull, []
    if proof != (memo["base"], memo["tree"]):
        return _manual(item, revision, "Сборка изменилась или отсутствует квитанция checkout", checkout=True), pull, []
    pull = _at(pull, memo["base"])
    verified = _verified_run(item, pull, current, memo["tree"])
    if pull.get("merged") and memo["tree"] == await github.landed_tree(
            item["repo"], pull, parents=(memo["base"], item["sha"])):
        verified["landed_merge"] = pull["merge_commit_sha"]
    return None, pull, [verified]


def _passed(item: Row, revision: int, reason: str, evidence: Row, approved: bool | None = True) -> roles.Done:
    async def effect() -> None:
        await _finish(item, revision, approved, reason, evidence)
    return roles.Done(json.dumps({"approved": approved, "reason": reason}, ensure_ascii=False), effect)


async def _by_rule(item: Row, revision: int, data: Row, memo: Row, reason: str) -> Any:
    """Return None to ask the independent reviewer if the PR was merged during this check."""
    stop, pull, _ = await _build(item, revision, data, memo)
    if stop:
        return stop
    if pull["state"] != "open":
        return None
    evidence = {"ci": memo["ci"], "ci_status": "success", "base": memo["base"], "policy": memo.get("policy"),
                "rule": "visual-only", "reviews": [],
                "coverage": {key: memo[key] for key in ("digest", "parts", "files", "unseen")}}
    return _passed(item, revision, reason, evidence)


async def prepare(row: Row) -> Any:
    return await _with_card(row, _ask)


def _decide(answer: roles.Answer) -> Step:
    async def step(row: Row, item: Row, revision: int, data: Row, goal: str) -> Any:
        try:
            memo = review.accept(row["memo"], answer)
        except (AttributeError, KeyError, TypeError, ValueError):
            return roles.Again("Нет заключения от подтверждённой модели")
        done = review.verdict(memo)
        if done is None:
            return roles.Again(f"Прочитано частей: {len(memo['reviews'])} из {memo['parts']}", memo=memo)
        stop, pull, runs = await _build(item, revision, data, memo)
        if stop:
            return stop
        text = await github.diff(item["repo"], pull["base"]["sha"], item["sha"])
        state, why = review.still_current(memo, item, pull, runs, text)
        if state == "stale":
            return _refuse(item, revision, why)
        if state == "again":
            return roles.Again(why, memo={})
        if state == "wait":
            return roles.Wait(why, POLL_S)
        approved, reason, evidence = done
        if merge := runs[0].get("landed_merge"):
            evidence = {**evidence, "landed_merge": merge}
        return _passed(item, revision, reason, evidence | {"policy": memo.get("policy")}, approved)
    return step


async def apply(row: Row, answer: roles.Answer) -> Any:
    return await _with_card(row, _decide(answer))


async def _on_quota(row: Row, _message: str) -> Any:
    """The Broker has already tried every subscription of the queue, so the engine asks again after the reset."""
    async def step(_row: Row, item: Row, revision: int, _data: Row, _goal: str) -> None:
        await review_follow.hold(item["room"], item["task_id"], revision)
    return await _with_card(row, step)


ROLE = roles.Role(ID, "ОТК", qa_broker.QUEUE, prepare, apply, qa_switch.engine_works, _named, intake, on_quota=_on_quota)
