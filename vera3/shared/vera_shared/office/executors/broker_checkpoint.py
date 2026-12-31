"""Continue a Claude agent-git shutdown checkpoint under the current Office lease."""
from __future__ import annotations

import re
from dataclasses import replace

from vera_shared.office.executors.broker_branch import look_up_branch
from vera_shared.office.executors.broker_continue_lost import RESUME, _next_key, replace_run
from vera_shared.office.executors.broker_guard import handover_problem
from vera_shared.office.executors.broker_pr import previous_pull
from vera_shared.office.executors.broker_progress import RunOutcome, full_sha
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder

CHECKPOINT = "checkpoint_resume_required"
SAVED = (
    "Брокер сохранил незавершённые изменения в этой ветке. Проверь их, продолжи работу "
    "с сохранённого коммита и проверь весь результат перед сдачей. Исходное задание ниже.\n\n")


def checkpoint_flow(run: ActiveRun, outcome: RunOutcome) -> bool:
    return outcome.error_class == CHECKPOINT or bool(run.request and run.request.checkpoint_target)


async def _original_base(run: ActiveRun) -> tuple[str, str] | None:
    req = run.request
    if req is None or not run.ready_sha or not re.fullmatch("[0-9a-f]{40}", run.ready_sha):
        return None
    if not req.base_branch:
        if req.base_sha or req.checkpoint_target or run.base_branch not in ("main", "master"):
            return None
        return run.base_branch, run.ready_sha
    if (req.base_branch != run.base_branch or req.base_sha != run.ready_sha
            or not re.fullmatch(rf"office/{re.escape(run.project_key)}/run-[1-9]\d{{0,18}}", req.base_branch)):
        return None
    if req.checkpoint_target:
        if (req.checkpoint_target not in ("main", "master") or not req.checkpoint_origin
                or not re.fullmatch("[0-9a-f]{40}", req.checkpoint_origin)):
            return None
        return req.checkpoint_target, req.checkpoint_origin
    if run.rework and run.rework.replaces:
        past = await previous_pull(run.project_key, run.task_id, run.rework.replaces)
        if past and past.open and past.branch == req.base_branch and past.base in ("main", "master"):
            return past.base, past.base_sha
    return None


async def checkpoint_result(who: LeaseHolder, run: ActiveRun, outcome: RunOutcome) -> dict | None:
    """Only a verified, completed continuation can be reviewed. Otherwise continue or block."""
    req = run.request
    run.checkpoint_block = "Сохранённая работа требует проверки перед сдачей"
    if (not req or run.stale or run.mismatch or run.cancelled or run.stop_asked or run.retaken
            or run.submitter not in (None, who.principal) or who.capability != "agent:claude"
            or req.capability != who.capability or req.project_key != run.project_key
            or req.task_id != run.task_id or req.idempotency_key != run.key
            or outcome.incomplete or (outcome.error_class != CHECKPOINT and outcome.kind != "completed")):
        return None
    if problem := await handover_problem(who, run):
        run.checkpoint_block = f"Продолжение остановлено ({problem})"
        return None
    base = await _original_base(run)
    pub = run.publication
    if (not base or not pub or pub.get("error_class") or pub.get("project_key") != run.project_key
            or pub.get("base_sha") != run.ready_sha):
        return None
    branch = req.base_branch or f"office/{run.project_key}/run-{run.run_id}"
    if (outcome.kind == "completed" and req.base_branch and pub.get("files") == 0
            and (pub.get("branch"), pub.get("head_sha")) in ((None, None), (branch, req.base_sha))
            and not run.publishing):
        # The second run only verified the saved edits. Review that exact remote commit.
        pub = {**pub, "branch": branch, "head_sha": req.base_sha}
    elif (pub.get("branch") != branch or not full_sha(pub) or pub.get("head_sha") == run.ready_sha
          or not isinstance(pub.get("files"), int) or pub["files"] <= 0
          or (run.publishing and any(run.publishing.get(k) != pub.get(k)
                                    for k in ("project_key", "branch", "base_sha", "head_sha")))):
        return None
    if run.branch_state is None:
        run.branch_state = await look_up_branch(pub)
    if run.branch_state != "confirmed":
        run.checkpoint_block = "Не подтверждено совпадение удалённой ветки и сохранённого коммита"
        return None
    target, origin = base
    if outcome.kind == "completed":
        run.checkpoint_block = None
        run.published = pub
        return {**pub, "base_sha": origin}
    if (key := _next_key(run.key)) is None:
        run.checkpoint_block = "Исчерпан лимит продолжений, сохранённая ветка требует проверки"
        return None
    request = replace(req, idempotency_key=key, session_id=run.session or req.session_id,
                      prompt=SAVED + req.prompt.removeprefix(RESUME).removeprefix(SAVED),
                      base_branch=branch, base_sha=pub["head_sha"], conflicts=[],
                      checkpoint_target=target, checkpoint_origin=origin)
    await replace_run(who, run, request)
    return None
