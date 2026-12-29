"""ОТК as an engine role: takes submissions with a green CI, asks the model, writes the verdict to the card.

`prepare` and `apply` may repeat and write nothing: the card changes only in `intake` and in `Done.effect`.
`ROLE` is registered in `dashboard.background` and works with OFFICE_QA_ENGINE=1, or with `task_id@sha` for one submission.
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from vera_shared.room import (
    qa,
    qa_broker,
    qa_queue,
    qa_source,
    qa_switch,
    qa_take,
    qa_verdict,
)
from vera_shared.room.task_errors import TaskBusy

from dashboard.console import office_qa as review
from dashboard.console import office_qa_github as github
from dashboard.console import office_qa_visual as visual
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
    """A review the engine already performs. If its event ended without a verdict, a person takes the card."""
    if item["state"] != "qa_running" or not (event := item["run"] and await store.find(item["run"])):
        return False
    if event["state"] in ENDED:
        async with st.atomic():
            await _finish(item, item["revision"], None, event.get("error") or "Проверка остановлена без заключения")
    return True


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

async def _review_pull(item: Row, pull: Row | None = None) -> Row:
    if pull is None:
        pull = await github.pull(item["repo"], item["pr"])
    if pull.get("state") != "open" or qa_source.pull_problem(item, pull):
        return pull
    # GitHub PR.base.sha can be the stale base at PR creation; verify the live target.
    branch = pull["base"]["ref"]
    try:
        body = (await github._get(f"/repos/zapleoceo/{item['repo']}/git/ref/heads/{branch}")).json()
    except github.Missing as exc:
        raise github.Later("Не подтверждена текущая база PR") from exc
    base = body["object"]["sha"]
    if body.get("ref") != f"refs/heads/{branch}" or body["object"].get("type") != "commit" or not qa.SHA.fullmatch(base):
        raise github.Later("Не подтверждена текущая база PR")
    return {**pull, "base": {**pull["base"], "sha": base}}


def _verified_run(item: Row, pull: Row, run: Row, tree: str) -> Row:
    # Only after the actual checkout proof equals the current target may the stale
    # link base be normalized for the pure readiness/verification functions.
    links = [{**p, "base": {**(p.get("base") or {}), "sha": pull["base"]["sha"]}}
             for p in run.get("pull_requests") or []
             if p.get("number") == item["pr"] and (p.get("head") or {}).get("sha") == item["sha"]]
    return {**run, "pull_requests": links, "tested_tree": tree}


async def _take(item: Row, runs: list[Row]) -> None:
    try:
        pull = await github.pull(item["repo"], item["pr"])
    except github.Missing:
        if item.get("checkout_recovery"):
            return
        await qa_verdict.reject_source(item["room"], item["task_id"], item["revision"], "PR не найден.")
        return
    run = qa_source.latest_linked_run(item, runs)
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
    pull = await _review_pull(item, pull)
    tree = await github.checkout_tree(item, pull, run)
    if not tree:
        if await github.preview_checkout(item["repo"], run):
            return  # green preview, still waiting for the real proof
        if item.get("checkout_recovery"):
            return
        await qa_verdict.missing_checkout(item["room"], item["task_id"], item["revision"], pull["base"]["sha"])
        return
    verified = _verified_run(item, pull, run, tree)
    state, _ = review.readiness(item, pull, [verified])
    if state == "go":
        if item.get("checkout_recovery") and (run["id"], run["run_attempt"], pull["base"]["sha"], tree) == tuple(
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
            return _manual(item, revision, f"Проверка не удалась {row['failures']} раз подряд: {row.get('error')}")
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
        pull = await _review_pull(item)
        if problem := qa_source.pull_problem(item, pull):
            return _refuse(item, revision, problem)
        if pull["base"]["sha"] != data["base"]:
            return _manual(item, revision, "База PR изменилась после проверки CI, ждём новую квитанцию", checkout=True)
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
    return review.request(memo, text, goal, policy.prompt)


async def _merged_checkout(item: Row, data: Row, memo: Row, pull: Row, runs: list[Row]) -> Row | None:
    """Recover only a link lost after the engine already started this exact review."""
    if (item["repo"] != "muai" or not data.get("run") or item.get("review_base") or not pull.get("merge_commit_sha")
            or any(data.get(k) != item[k] for k in ("repo", "pr", "sha"))
            or any(data.get(k) != memo[k] for k in ("ci", "sha", "base", "tree"))
            or type(data.get("ci_attempt")) is not int):
        return None

    def exact(pr, candidates):
        if (pr.get("number") != item["pr"] or pr.get("state") != "closed" or pr.get("merged") is not True
                or pr.get("merge_commit_sha") != pull["merge_commit_sha"] or qa_source.pull_problem(item, pr)
                or pr["base"]["sha"] != data["base"] or len(candidates) >= 100):
            return None
        own = [r for r in candidates if qa_source.own_run(item, r)]
        if any(type(r.get(k)) is not int or r[k] < 1 for r in own for k in ("id", "run_number", "run_attempt")):
            return None
        latest = qa_source.latest_run(item, own)
        if (not latest or sum(r["run_number"] == latest["run_number"] for r in own) != 1
                or latest.get("pull_requests") != [] or latest.get("id") != data["ci"]
                or latest.get("run_attempt") != data["ci_attempt"] or latest.get("status") != "completed"
                or latest.get("conclusion") != "success"):
            return None
        return latest

    run = exact(pull, runs)
    if not run or await github.checkout_proof(item, run, historical=True) != (data["base"], data["tree"]):
        return None
    if await github.landed_tree(item["repo"], pull, parents=(data["base"], item["sha"])) != data["tree"]:
        return None
    # A rerun, another workflow run or a revert may have arrived during the receipt reads.
    fresh = await _review_pull(item)
    latest = exact(fresh, await github.runs_of(item["repo"], item["sha"]))
    if not latest or latest["run_number"] != run["run_number"]:
        return None
    # The immutable parents and the running review together prove this PR link.
    link = {k: fresh[k] for k in ("number", "base", "head")}
    return _verified_run(item, fresh, {**latest, "pull_requests": [link],
                                       "landed_merge": fresh["merge_commit_sha"]}, data["tree"])


async def _build(item: Row, revision: int, data: Row, memo: Row) -> tuple[Any, Row, list[Row]]:
    """(refusal, pull, runs): right before a verdict the PR, its CI and the tested tree must be unchanged."""
    runs = await github.runs_of(item["repo"], item["sha"])
    current = qa_source.latest_linked_run(item, runs)
    green = current is not None and current["status"] == "completed" and current["conclusion"] == "success"
    proof = None
    if green and current["id"] == memo["ci"] and current.get("run_attempt") == data.get("ci_attempt"):
        proof = await github.checkout_proof(item, current)
    # A merge can land while checkout evidence is being read. Read the authoritative PR last.
    pull = await _review_pull(item)
    if problem := qa_source.pull_problem(item, pull):
        return _refuse(item, revision, problem), pull, []
    if pull.get("merged") and not current:
        if recovered := await _merged_checkout(item, data, memo, pull, runs):
            return None, pull, [recovered]
        return _manual(item, revision, "PR слит во время проверки, сверьте checkout в логах CI", checkout=True), pull, []
    if not green:
        return roles.Wait("CI этого SHA ещё не завершён успешно", POLL_S), pull, []
    if proof != (pull["base"]["sha"], memo["tree"]) or memo["base"] != pull["base"]["sha"]:
        return _manual(item, revision, "Сборка изменилась или отсутствует квитанция checkout", checkout=True), pull, []
    tree = memo["tree"]
    if pull.get("merged") and tree != await github.landed_tree(item["repo"], pull):
        return _manual(item, revision, "Дерево слитого PR не подтверждено квитанцией checkout", checkout=True), pull, []
    return None, pull, [_verified_run(item, pull, current, tree)]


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
        if runs[0].get("landed_merge") and pull.get("merged"):
            evidence = {**evidence, "landed_merge": pull["merge_commit_sha"]}
        return _passed(item, revision, reason, evidence | {"policy": memo.get("policy")}, approved)
    return step


async def apply(row: Row, answer: roles.Answer) -> Any:
    return await _with_card(row, _decide(answer))


async def _on_quota(row: Row, _message: str) -> Any:
    """Offer the card to independent reviewers."""
    async def step(_row: Row, item: Row, revision: int, _data: Row, _goal: str) -> roles.Fail:
        return _manual(item, revision, "Лимит подписки исчерпан")
    return await _with_card(row, step)


ROLE = roles.Role(ID, "ОТК", qa_broker.QUEUE, prepare, apply, qa_switch.engine_works, _named, intake, on_quota=_on_quota)
