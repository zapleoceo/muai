"""Автозакрытие инцидентов CI, которые завёл приём, с доказательством из GitHub (`ci_resolve`).

Закрывается только своя карточка приёма и только когда её никто не остановил: пауза, блок владельца,
незавершённый ОТК, серверный прогон, передача оставляют её живой. ОТК обычных карточек разработки
здесь не проходит и не меняется. Действует при `OFFICE_MAIL_INTAKE=on`; в `dry` — только журнал.
"""
from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db import studio_state as st
from vera_shared.db.engine import get_session
from vera_shared.db.models_department import DepartmentRunRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.office.mail_intake import (
    ci_github,
    ci_green_head,
    ci_resolve,
    ci_rules,
    ci_service,
)
from vera_shared.office.mail_intake import repository as repo
from vera_shared.office.mail_intake.ci_github import GithubRateLimited, GithubUnavailable
from vera_shared.office.pm_ci_provenance import ci_provenance, matching_source_hold
from vera_shared.office.pm_estimates import MISSING_ESTIMATE, PREPARATION, pm_rows
from vera_shared.office.pm_intake import KIND
from vera_shared.office.pm_owner_choice import CHOOSING, ISSUED, PM_WAITING_ASSIGNEE, owner_assigned
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.owner_block import (
    owner_block,
    owner_continue_event,
    pause_state,
    snooze_until,
)
from vera_shared.room.personal import is_personal
from vera_shared.room.qa import KINDS as QA_KINDS
from vera_shared.room.qa import _guard, latest
from vera_shared.room.source_kind import AGENT, SERVICE
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import clear_holder_wait
from vera_shared.room.task_status import CANCELLED, DONE
from vera_shared.room.transitions import HANDOFF, LEASE, By, drop_lease, move
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

log = logging.getLogger(__name__)
PER_PASS = 4  # без токена у GitHub 60 запросов в час на всех
_offset = 0  # очередь по кругу: открытые PR не должны заслонять остальные карточки


@dataclass(frozen=True)
class Incident:
    task_id: str
    repo: str
    prs: tuple[int, ...]  # из событий приёма и, сверх них, из ссылок карточки
    failed_prs: tuple[int, ...]  # только из событий: связь с упавшим коммитом проверял приём
    runs: tuple[ci_resolve.Failed, ...]
    workflows: tuple[int, ...]  # пусто, если хоть одно старое событие их не назвало
    last_event: int
    source: ci_green_head.Failure | None


def _well_formed(data: Any) -> bool:
    """Повреждённое событие оставляет свою карточку живой и не останавливает остальные."""
    if not isinstance(data, dict) or not isinstance(data.get("repo"), str):
        return False
    prs, workflow = data.get("prs", []), data.get("workflow")
    return (all(type(data.get(k)) is int for k in ("run_id", "run_attempt"))
            and isinstance(prs, list) and all(type(n) is int for n in prs)
            and (workflow is None or type(workflow) is int))


def _own(row: RoomTaskRow) -> bool:
    return row.created_by == repo.AGENT and not is_personal(row)


def _incident(row: RoomTaskRow, events: list[Any]) -> Incident | None:
    data = [e.data for e in events if _well_formed(e.data)]
    repos = {d["repo"] for d in data}
    if len(repos) != 1 or len(data) != len(events):
        return None
    name = repos.pop()
    pull = re.compile(rf"https://github[.]com/{re.escape(name)}/pull/([1-9][0-9]*)", re.I)
    linked = {int(m[1]) for ref in row.refs or () if isinstance(ref, dict)
              and (m := pull.match(str(ref.get("ref") or "")))}
    failed = set().union(*(d.get("prs", []) for d in data))
    if not failed:  # редактируемая ссылка может только добавить условие, но не стать доказательством
        return None
    workflows = {d.get("workflow") for d in data}
    source = (ci_green_head.source(row.task_id, data[0])
              if len(events) == 1 and events[0].source_kind == SERVICE and linked <= failed else None)
    return Incident(row.task_id, name, tuple(sorted(linked | failed)),
                    tuple(sorted(failed)),
                    tuple(sorted({(d["run_id"], d["run_attempt"]) for d in data})),
                    () if None in workflows else tuple(sorted(workflows)), events[-1].id, source)


async def _candidates() -> list[Incident]:
    async with get_session() as s:
        found = []
        for row in await repo.live_cards(s):
            if _own(row):
                try:
                    events = await repo.failures(s, row.task_id)
                    incident = _incident(row, events) if events else None
                except Exception:  # одна испорченная запись не останавливает остальные карточки
                    log.exception("ci incidents: %s unreadable", row.task_id)
                    continue
                if incident:
                    found.append(incident)
        return found


async def _paused(s: AsyncSession, row: RoomTaskRow) -> bool:
    try:
        await _guard(s, row)
    except TaskBusy:
        return True
    until = await snooze_until(s, row.room, row.task_id)
    return (bool(until and until > utc_naive_now()) or (await owner_block(s, row)).active
            or any((await pause_state(s, row.room, row.task_id)).values()))


def _pm_preclaim_qa(row: RoomTaskRow, event: RoomTaskEventRow | None) -> bool:
    return bool(event and event.kind == "qa_required" and event.agent == "office_dashboard"
                and event.source_kind == SERVICE and row.fencing_token == 0 and not row.lease_holder
                and type((event.data or {}).get("ci_event_id")) is int)


async def held_back(s: AsyncSession, row: RoomTaskRow, incident: Incident,
                    found: ci_resolve.Resolution) -> str | None:
    """Почему карточку нельзя закрыть без человека; None — можно."""
    if await _paused(s, row):
        return "paused"
    if await unresolved(s, row.room, row.task_id) or await attestation_for(s, row.room, row.task_id):
        return "running"
    # Заключение ОТК не нужно, но выложен должен быть именно тот код, который сдали по карточке.
    event = await latest(s, row)
    if found.green:
        doc = (await pm_rows(s, [row])).get((row.room, row.task_id), {})
        if found.merged and doc.get("ci_source_task_id"):
            proof = await s.get(RoomTaskEventRow, incident.last_event)
            if (found.green.failed == incident.source and not row.owner and not event
                    and not await owner_assigned(s, row)
                    and await _held_source(s, row, incident, lock=True, green_ci=True)
                    and await matching_source_hold(s, row, doc["ci_source_task_id"], proof)):
                return None
            return "protected"
        if not (found.green.failed == incident.source and doc.get("ci_event_id") == incident.last_event
                and repo.development_project_matches(row, incident.repo)
                and row.status == "open" and row.fencing_token == 0 and not row.lease_holder
                and row.responsible == PM_WAITING_ASSIGNEE and not await owner_assigned(s, row)
                and not row.owner and not row.pending_handoff_to and not row.recovery_hold
                and not row.depends_on and not row.waiting_until and not row.waiting_decision_owner
                and not any(doc.get(k) for k in ("manual", "engine", "broker_job", "trusted",
                                                 "ci_source_task_id", "ci_review", "ci_deploy_review"))):
            return "protected"
        if row.auto_pickup:
            return None if await _untouched_pm_issue(s, row, doc, event, incident.repo) else "protected"
        if (event or row.waiting_reason != MISSING_ESTIMATE or doc.get("work_estimate")
                or doc.get("estimate_pending") is not True or doc.get("state") not in ("queued", "retry", "failed", "ready")):
            return "protected"
        return None
    # The PM's pre-claim requirement is not a developer's submission. A proven external
    # resolution can still close this untouched incident, never an actual code review.
    if (event and _pm_preclaim_qa(row, event)
            and (await pm_rows(s, [row])).get((row.room, row.task_id), {}).get("ci_event_id")
            == event.data["ci_event_id"]):
        event = None
    if event and not (event.kind == "qa_required" and (event.data or {}).get("qa_required") is False):
        data = event.data or {}
        submitted = data.get("pr")
        if submitted and (str(data.get("repo", "")).casefold() != incident.repo.split("/")[1].casefold()
                          or submitted not in incident.failed_prs
                          or dict(found.heads).get(submitted, "") != data.get("sha")):
            return "qa"  # по карточке сдан другой PR или другая версия: выложено не то
    return None


async def _close(incident: Incident, found: ci_resolve.Resolution) -> str:
    async with get_session() as s:
        row = await repo.lock_card(s, incident.task_id)
        if row is None or not _own(row):
            return "gone"
        events = await repo.failures(s, row.task_id)
        if not events or events[-1].id != incident.last_event or _incident(row, events) != incident:
            return "changed"
        if reason := await held_back(s, row, incident, found):
            return reason
        holder, fencing = row.lease_holder, row.fencing_token
        move(row, DONE, by=By.INCIDENT)
        drop_lease(row, (*LEASE, *HANDOFF))
        clear_holder_wait(row)
        now = utc_naive_now()
        row.note, row.updated_at = found.proof(), now
        await repo.close_card(s, row, fencing=fencing, data=found.data(), to_agent=holder)
    return "closed"


async def _ci_routing_only(s: AsyncSession, row: RoomTaskRow, doc: dict, proof: RoomTaskEventRow) -> bool:
    """A metadata correction changes the route, never the verified intake objective."""
    if (row.waiting_until or row.pending_handoff_to or row.recovery_hold or row.paths
            or doc.get("sources") != [row.task_id] or row.title != doc.get("title")
            or doc.get("goal") != f"{proof.text}\n{ci_rules.REPAIR_FAILURE}"
            or any(doc.get(key) for key in ("trusted", "manual", "engine", "broker_job", "ci_deploy_review"))):
        return False
    event = RoomTaskEventRow
    same = (event.room == row.room, event.task_id == row.task_id)
    # Only an owner Continue may have re-enabled automatic pickup during a PM hold.
    if row.auto_pickup and not await s.scalar(select(event.id).where(
            *same, event.id > proof.id, owner_continue_event(), event.data["auto_pickup"].as_boolean().is_(True))):
        return False
    before = {"responsible": PM_WAITING_ASSIGNEE, "next_action": row.waiting_reason}
    after = {"responsible": row.responsible, "next_action": row.next_action}
    if before == after:
        return True
    changes = (await s.scalars(select(event).where(
        *same, event.id > proof.id, event.kind == "metadata_updated",
        event.data["after"].as_string().is_not(None),
    ))).all()
    return (len(changes) == 1 and changes[0].source_kind == AGENT
            and changes[0].data == {"before": before, "after": after})


async def _held_source(s: AsyncSession, row: RoomTaskRow, incident: Incident, *, lock: bool = False,
                       green_ci: bool = False) -> tuple[dict, dict, str | None] | None:
    """Only a verified green incident may finish after its routing was corrected."""
    doc = await st.find(KIND, row.task_id)
    if not (_own(row) and doc and doc.get("ci_source_task_id") and not doc.get("ci_review")
            and doc.get("state") == "ready" and doc.get("estimate_pending") is True
            and doc.get("ci_event_id") == incident.last_event and await ci_provenance(s, row, doc)
            and row.status == "open" and row.fencing_token == 0 and not row.lease_holder
            and row.waiting_decision_owner == PM_WAITING_ASSIGNEE and row.waiting_reason == doc.get("reason")
            and not row.depends_on and not await _paused(s, row) and not await latest(s, row)
            and not await unresolved(s, row.room, row.task_id) and not await attestation_for(s, row.room, row.task_id)):
        return None
    proof = await s.get(RoomTaskEventRow, doc["ci_event_id"])
    routed = row.auto_pickup or row.responsible != PM_WAITING_ASSIGNEE or row.next_action != row.waiting_reason
    if routed and not (green_ci and await _ci_routing_only(s, row, doc, proof)):
        return None
    source = await s.get(RoomTaskRow, (row.room, doc["ci_source_task_id"]),
                         with_for_update=lock, populate_existing=lock)
    if source and (is_personal(source) or source.lease_holder or source.pending_handoff_to or source.recovery_hold):
        return None
    if source and source.status == "open" and row.task_id in (source.depends_on or ()):
        if await _paused(s, source) or await unresolved(s, source.room, source.task_id):
            return None
        return doc, proof.data, "downstream"
    if routed:
        return None  # only the reverse dependency proves installation is a separate task
    return doc, proof.data, source.status if source else None


async def _still_failed(http: httpx.AsyncClient, incident: Incident, proof: dict) -> bool:
    """A newer, pending, green or otherwise unverified head never reopens development."""
    if len(incident.prs) != 1 or incident.prs != tuple(proof.get("prs", [])):
        return False
    run = await ci_github.fetch_run(http, incident.repo, proof["run_id"])
    if (not run.identity_proven or run.run_attempt != proof["run_attempt"] or run.head_sha != proof.get("head_sha")
            or run.workflow_id != proof.get("workflow") or ci_rules.skip_reason(run, None)):
        return False
    newest = await ci_github.latest_on_branch(http, run, completed=False)
    if newest != run:
        return False
    pull = await ci_github.get(http, f"/repos/{incident.repo}/pulls/{incident.prs[0]}")
    if run.event == "push" and pull.get("state") == "closed":
        base = pull.get("base") or {}
        return bool(run.head_repo == run.provider_repo and pull.get("merged_at")
                    and pull.get("merge_commit_sha") == run.head_sha
                    and run.head_branch == base.get("ref") == (base.get("repo") or {}).get("default_branch"))
    return bool(pull.get("state") == "open" and (pull.get("head") or {}).get("sha") == run.head_sha)


async def _reconcile_hold(http: httpx.AsyncClient, incident: Incident) -> str:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, (repo.ROOM, incident.task_id))
        snapshot = await _held_source(s, row, incident) if row else None
    if not snapshot or snapshot[2] not in (DONE, CANCELLED, None, "downstream"):
        return "unresolved"
    doc, proof, status = snapshot
    # Cancelled/missing work is a PM decision, not permission to restart it.
    retry = status in (DONE, "downstream")
    if retry and not await _still_failed(http, incident, proof):
        return "unresolved"
    async with st.atomic(), st._use() as s:
        row = await repo.lock_card(s, incident.task_id)
        if not row or await _held_source(s, row, incident, lock=True) != snapshot:
            return "changed"
        if await repo.linked_development(s, proof, incident_id=row.task_id):
            return "unresolved"
        now = utc_naive_now()
        if retry:
            reason = MISSING_ESTIMATE
            row.waiting_until, row.waiting_decision_owner = None, None
            body = dict(doc, ci_source_task_id=None, state="queued", stage=PREPARATION, reason=reason,
                        brief=None, estimate_draft=None, work_estimate=None,
                        broker_key=None, broker_job=None, broker_context=None,
                        engine=None, until="", attempts=doc.get("attempts", 0) + 1)
            action, result = "ci_source_requeue", "pm_requeued"
        else:
            reason = (f"Ждёт: PM проверит завершение карточки {doc['ci_source_task_id']}. "
                      "Источник отменён или отсутствует; автоматически не возобновляем.")
            body = dict(doc, reason=reason, ci_review=True)
            action, result = "ci_source_review", "pm_review"
        row.waiting_reason = row.next_action = reason
        row.updated_at = now
        await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", agent=repo.AGENT,
                           source_kind=SERVICE, text=reason, data={"action": action,
                           "ci_event_id": doc["ci_event_id"], "ci_source_task_id": doc["ci_source_task_id"]})
        await st.put(KIND, row.task_id, body)
    return result


def _pm_note(event: RoomTaskEventRow, qa_id: int, repo_name: str) -> bool:
    data = event.data
    if event.id >= qa_id and (repo_name != ci_resolve.MUAI or event.agent != "dot"):
        return False
    if not (event.source_kind == AGENT and event.kind == "metadata_updated"
            and event.agent and event.agent not in ("owner", "dima")
            and isinstance(data, dict) and data.keys() == {"before", "after"}):
        return False
    return all(isinstance(fields, dict) and fields.keys() == {"next_action", "responsible"}
               and isinstance(fields["next_action"], str) and fields["responsible"] == PM_WAITING_ASSIGNEE
               for fields in data.values())


async def _untouched_pm_issue(s: AsyncSession, row: RoomTaskRow, doc: dict,
                              event: RoomTaskEventRow | None, repo_name: str) -> bool:
    if not (event and _pm_preclaim_qa(row, event) and event.data["ci_event_id"] == doc["ci_event_id"]
            and event.data.get("qa_required") is True and not event.data.get("pr")
            and not event.data.get("no_code") and row.estimate_hours is None and not row.waiting_reason
            and doc.get("state") == "ready" and doc.get("estimate_pending") is False
            and doc.get("stage") in (CHOOSING, ISSUED) and doc.get("responsible") == row.responsible
            and doc.get("work_estimate") and not any(doc.get(key) for key in (
                "manual", "executor_principal", "executor_instance", "executor_epoch"))):
        return False
    # Later PM paperwork must not hide earlier QA, an offer or an operator's intervention.
    prior_work = await s.scalars(select(RoomTaskEventRow).where(
        RoomTaskEventRow.room == row.room, RoomTaskEventRow.task_id == row.task_id,
        RoomTaskEventRow.id != event.id,
        or_(RoomTaskEventRow.source_kind.is_distinct_from(SERVICE),
            RoomTaskEventRow.kind.in_((*QA_KINDS, "review", "offer_sent")),
        )))
    return all(_pm_note(change, event.id, repo_name) for change in prior_work)


async def _review_deploy(incident: Incident, drift: ci_resolve.DeployDrift) -> str:
    """Reframe an untouched incident once. The usual PM estimate still gates it."""
    async with st.atomic(), st._use() as s:
        row = await repo.lock_card(s, incident.task_id)
        if not (row and _own(row) and repo.development_project_matches(row, incident.repo)
                and row.status == "open" and not row.fencing_token and not row.lease_holder
                and not row.owner and not row.pending_handoff_to and not row.depends_on
                and row.responsible == PM_WAITING_ASSIGNEE
                and not row.waiting_decision_owner and not row.waiting_until
                and not await owner_assigned(s, row)):
            return "unresolved"
        events = await repo.failures(s, row.task_id)
        if not events or _incident(row, events) != incident:
            return "changed"
        doc = await st.find(KIND, row.task_id)
        if not (doc and doc.get("ci_event_id") == incident.last_event
                and not any(doc.get(k) for k in ("ci_source_task_id", "ci_review", "ci_deploy_review",
                                                 "broker_job", "trusted"))
                and await ci_provenance(s, row, doc)):
            return "unresolved"
        event = await latest(s, row)
        if row.auto_pickup:
            if not await _untouched_pm_issue(s, row, doc, event, incident.repo):
                return "unresolved"
        elif (event or row.waiting_reason != MISSING_ESTIMATE or doc.get("work_estimate")
              or doc.get("estimate_pending") is not True or doc.get("state") not in ("queued", "retry", "failed", "ready")):
            return "unresolved"
        if engine := doc.get("engine"):
            run = await s.get(DepartmentRunRow, engine)
            if not (run and run.state in ("failed", "done") and run.source == "office"
                    and run.kind == "brief" and run.agent == "pm"
                    and run.data.get("payload", {}).get("task_id") == row.task_id):
                return "unresolved"  # no interrupting an active request or reversing a cancellation
        now = utc_naive_now()
        gate = await check_new_lease(s, row, now, agent=repo.AGENT, via="next")
        expected_gate = None if row.auto_pickup else "pm_estimate_pending"
        if ((gate.code if gate else None) != expected_gate or await _paused(s, row)
                or await unresolved(s, row.room, row.task_id) or await attestation_for(s, row.room, row.task_id)
                or await repo.linked_development(s, events[-1].data, incident_id=row.task_id)):
            return "unresolved"
        proof = dict(asdict(drift), ci_event_id=incident.last_event, repo=incident.repo, pr=incident.prs[0])
        goal = (f"Только проверка {incident.repo} PR #{incident.prs[0]}. После слияния {drift.merge} "
                f"изменены пути ({drift.changed_paths}). Выпуск {drift.deployed} подтверждён "
                f"https://github.com/{incident.repo}/actions/runs/{drift.run_id}/attempts/{drift.attempt}. "
                "Сверить с текущим выпуском, подтвердить сохранение исправления доказательствами "
                "или передать расхождение PM. Без изменения кода, запуска CI и выкладки.")
        # A new attempt key prevents a late development brief from issuing this review.
        body = dict(doc, title=f"Проверка выпуска {incident.repo} #{incident.prs[0]}", goal=goal,
                    ci_deploy_review=proof, state="queued", stage=PREPARATION, reason=MISSING_ESTIMATE,
                    estimate_pending=True, brief=None, estimate_draft=None, work_estimate=None, engine=None,
                    broker_key=None, broker_context=None, until="",
                    attempts=doc["attempts"] + 1)
        row.auto_pickup, row.waiting_reason = False, MISSING_ESTIMATE
        row.next_action, row.updated_at = goal, now
        await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated", agent=repo.AGENT,
                           source_kind=SERVICE, text=goal, data=dict(proof, action="ci_deploy_review"))
        await st.put(KIND, row.task_id, body)
    return "pm_review"


async def run_once(transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    global _offset
    current = ci_service.mode()
    if current == "off":
        return {"mode": "off"}
    cards = await _candidates()
    start = _offset % len(cards) if cards else 0
    batch = (cards[start:] + cards[:start])[:PER_PASS]
    _offset = start
    done: dict[str, int] = {}
    async with ci_github.client(transport) as http:
        for incident in batch:
            try:
                found = await ci_resolve.resolve(http, incident.repo, incident.prs,
                                                 incident.runs, incident.workflows,
                                                 incident.prs == incident.failed_prs and len(incident.workflows) == 1,
                                                 incident.source)
            except GithubRateLimited as e:
                log.warning("ci incidents: GitHub rate limit, retry next pass: %s", e)
                break  # очередь не сдвигается: с этой карточки начнёт следующий проход
            except GithubUnavailable as e:
                log.warning("ci incidents: %s not checked: %s", incident.task_id, e)
                _offset += 1
                continue
            except Exception:
                log.exception("ci incidents: %s failed", incident.task_id)
                _offset += 1
                continue
            _offset += 1
            if not isinstance(found, ci_resolve.Resolution):
                try:
                    if current != "on":
                        outcome = "unresolved"
                    elif isinstance(found, ci_resolve.DeployDrift):
                        outcome = await _review_deploy(incident, found)
                    else:
                        outcome = await _reconcile_hold(http, incident)
                except GithubRateLimited:
                    _offset -= 1
                    break
                except GithubUnavailable:
                    outcome = "unresolved"
                except Exception:
                    log.exception("ci incidents: %s hold reconciliation failed", incident.task_id)
                    outcome = "unresolved"
            elif current == "dry":
                log.info("ci incidents (dry): would close %s", incident.task_id)
                outcome = "would_close"
            else:
                outcome = await _close(incident, found)
            done[outcome] = done.get(outcome, 0) + 1
    return {"mode": current, **done}
