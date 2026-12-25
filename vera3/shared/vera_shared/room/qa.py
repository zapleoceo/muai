"""Versioned development review. Every transition holds the same card lock as release."""
from __future__ import annotations

import re
from contextlib import nullcontext
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.full_brief import whole_step
from vera_shared.redact_view import redact_view
from vera_shared.room.messages import add_message
from vera_shared.room.owner_block import owner_continue_event
from vera_shared.room.privacy import visible
from vera_shared.room.qa_independence import (
    LEASE,
    RESERVE,
    authors_of,
    back_to_server,
    free_for_person,
    is_author,
    may_review,
    require_independent,
    reserve_over,
    reserved_by,
    reserved_until,
    reviewer_of,
    same_worker,
    verdict_by,
)
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import held_row
from vera_shared.room.task_status import HELD_STATUSES
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

TRIAL = re.compile(r"\S+@[0-9a-f]{40}")


def engine_on() -> bool:
    """The one switch of the reviewer: on — the department engine starts reviews, off — the MCP worker does."""
    return _switch() == "on"


def _switch() -> str:
    return flags.mode("OFFICE_QA_ENGINE")


def engine_works() -> bool:
    """The engine may have work: all submissions, or the one named as `task_id@sha` for a trial."""
    return engine_on() or bool(TRIAL.fullmatch(_switch()))


def engine_owns(task_id: str, sha: str | None) -> bool:
    """The engine may work on events of this submission."""
    return engine_on() or engine_works() and _switch() == f"{task_id}@{sha}"


def engine_takes(task_id: str, state: str, data: dict[str, Any]) -> bool:
    """Who reviews this submission. A trial is one attempt: after it the MCP worker is in charge again."""
    return engine_owns(task_id, data.get("sha")) and (
        engine_on() or state == "qa_running" or not data.get("run"))


def _session(db):
    """The caller's open transaction, or an own one that commits on exit."""
    return get_session() if db is None else nullcontext(db)


def next_hour(at):
    return at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def _paused(row, label):
    """The author's own wait is not a pause: usually it waits for this very review."""
    return (row.recovery_hold or row.pending_handoff_to or label.owner_paused or label.question_with
            or label.state in ("needs_owner", "paused", "answered")
            or row.waiting_decision_owner in ("owner", "dima") and (row.waiting_reason or row.waiting_until))


async def _guard(db, row):
    labels = await attention_map(db, [row], utc_naive_now())
    if _paused(row, labels[row.room, row.task_id]):
        raise TaskBusy("ОТК приостановлен")


KINDS = ("qa_required", "qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_rejected", "qa_deployed")
WORKER = "office-qa"
REPOS = ("muai", "AIbroker", "sniffer")
SHA = re.compile("[0-9a-f]{40}")


async def latest(db, row):
    return await db.scalar(select(Event).where(Event.room == row.room, Event.task_id == row.task_id,
                           Event.kind.in_(KINDS)).order_by(Event.id.desc()).limit(1))


async def preserve_review_lease(db, row, previous):
    if previous and row.lease_until < previous:
        event = await latest(db, row)
        if (event and event.fencing_token == row.fencing_token
                and event.kind in ("qa_submitted", "qa_running", "qa_fallback")):
            row.lease_until = previous


def no_code(event) -> bool:
    """A reviewer's confirmation reuses the qa_required kind: no migration, never a code verdict."""
    return bool(event and event.kind == "qa_required" and (event.data or {}).get("no_code") is True)


REVIEW_REQUIRED = ("ОТК: сдайте PR и SHA через room_task_qa_submit и дождитесь заключения о коде. "
                   "Если задача выполнена без изменения кода, попросите другого агента "
                   "подтвердить это через room_task_qa_no_code.")


def _confirmed(event, row):
    """Work without code has no version, so the confirmation belongs to the one who did it."""
    return (no_code(event) and event.data.get("project") == row.project
            and same_worker((event.data.get("developer"), event.data.get("developer_instance")),
                            (row.lease_holder, row.holder_instance)))


def _own_verdict(event, row):
    return is_author((row.lease_holder, row.holder_instance), verdict_by(event.data))


async def require_review(db, row):
    """A verdict belongs to the submitted SHA: neither a new lease number nor a new holder cancels it."""
    event = await latest(db, row)
    if not event or event.kind == "qa_required" and (event.data or {}).get("qa_required") is False:
        return
    if _confirmed(event, row):
        return
    if event.kind not in ("qa_passed", "qa_deployed") or event.data.get("project") != row.project:
        raise TaskBusy(REVIEW_REQUIRED)
    if _own_verdict(event, row):
        raise TaskBusy("ОТК: заключение дал сам держатель карточки. Сдайте этот SHA ещё раз через "
                       "room_task_qa_submit, его проверит другой агент.")
    if await _back_for_rework(db, row, event):
        raise TaskBusy("ОТК: после заключения карточку вернули в очередь. Сдайте итоговый SHA через "
                       "room_task_qa_submit. Если код не менялся, прежнее заключение подтвердится сразу.")


def _technical(event):
    """Nobody judged the code: the model did not finish, or its source could not be read."""
    return event.kind == "qa_rejected" and not (event.data or {}).get("review")


def _same_version(event, data):
    """The same code needs no second review, whoever submits it now. A technical refusal is not a review."""
    old = event.data or {}
    return (event.kind != "qa_required" and not _technical(event)
            and all(old.get(k) == data[k] for k in ("repo", "pr", "sha", "project")))


async def _back_for_rework(db, row, event):
    """The card went back to work after the verdict, so whoever took it next has something to change.
    A lease that only ran out is not a return."""
    returned = or_(and_(Event.kind == "released", Event.data["status"].as_string() == "open"),
                   and_(Event.kind == "watchdog_action", Event.data["action"].as_string() == "pm_requeue"),
                   Event.kind == "recovered", owner_continue_event())
    return await db.scalar(select(Event.id).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.id > event.id, returned).limit(1)) is not None


async def _write(db, row, kind, data, text, agent=WORKER, to=None):
    row.updated_at = utc_naive_now()
    event = await record_event(db, room=row.room, task_id=row.task_id, kind=kind, agent=agent,
                               fencing_token=row.fencing_token, data=data, text=text,
                               session=row.holder_session if kind == "qa_submitted" else None,
                               source_kind="service" if agent == WORKER else "agent")
    if to:
        await add_message(db, room=row.room, task_id=row.task_id, message_id=f"qa-{event.id}",
                          from_agent=WORKER, to_agent=to, body=text,
                          status="request" if kind == "qa_fallback" else "info")
    return event


async def submit(*, room, task_id, agent, fencing_token, repo, pr, sha, instance=None):
    if repo not in REPOS or not SHA.fullmatch(sha) or type(pr) is not int or pr < 1:
        raise ValueError("Нужны репозиторий, номер PR и полный SHA")
    async with get_session() as db:
        row = await held_row(db, room, task_id, agent, fencing_token, instance)
        previous = await latest(db, row)
        if not previous or (previous.data or {}).get("qa_required") is False:
            return {"status": "qa_not_required"}
        await _guard(db, row)
        data = {"repo": repo, "pr": pr, "sha": sha, "developer": agent, "project": row.project,
                "developer_instance": row.holder_instance}
        if _same_version(previous, data) and not _own_verdict(previous, row):
            if previous.kind in ("qa_passed", "qa_deployed") and await _back_for_rework(db, row, previous):
                previous = await _write(db, row, previous.kind, {**previous.data, "carried_from": previous.id},
                                        f"ОТК: SHA {sha} не менялся, прежнее заключение действует")
            return {"status": previous.kind, "revision": previous.id,
                    **({"reason": previous.data["review"]} if previous.kind == "qa_rejected" else {})}
        if previous.kind in ("qa_running", "qa_fallback") and not reserve_over(previous, utc_naive_now()):
            raise TaskBusy(f"ОТК уже проверяет версию {previous.data.get('sha')}, резерв до "
                           f"{reserved_until(previous):%H:%M} UTC. Новый SHA можно сдать после заключения или "
                           "этого срока.")
        row.lease_until = max(row.lease_until, utc_naive_now() + LEASE)
        event = await _write(db, row, "qa_submitted", data, f"ОТК {repo} #{pr} {sha}", agent)
        return {"status": event.kind, "revision": event.id, "urgent": row.priority == 0}


NO_CODE = "no_code_confirmed"


async def confirm_no_code(*, room, task_id, reviewer, reason, instance=None):
    """An independent reviewer confirms the work was done without code changes and without a PR."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("Нужно обоснование: что проверено и почему изменения кода не требовались")
    if reviewer == WORKER:
        raise TaskBusy("Подтвердить задачу без кода может только агент, который проверил результат")
    async with get_session() as db:
        row = await _locked(db, room, task_id)
        if not row:
            raise TaskBusy("Карточка не найдена")
        if (row.status not in HELD_STATUSES or not row.lease_holder
                or not row.lease_until or row.lease_until <= utc_naive_now()):
            raise TaskBusy("Нет действующей аренды разработчика по карточке")
        who = await reviewer_of(db, reviewer, instance)
        await require_independent(db, row, who, no_code=True)
        previous = await latest(db, row)
        if not previous:
            raise TaskBusy("ОТК по карточке не назначен")
        if (previous.data or {}).get("qa_required") is False:
            return {"status": "qa_not_required"}
        submitted = await db.scalar(select(Event.id).where(
            Event.room == row.room, Event.task_id == row.task_id, Event.kind == "qa_submitted").limit(1))
        if previous.kind != "qa_required" or submitted:
            raise TaskBusy("По карточке уже сдан PR. Нужен обычный ОТК кода, "
                           "подтверждение без кода недоступно.")
        await _guard(db, row)
        if _confirmed(previous, row):
            return {"status": NO_CODE, "revision": previous.id}
        note = redact_view(reason)[:1500]
        data = {"no_code": True, "reason": note, "reviewer": reviewer, "reviewer_instance": who[1],
                "developer": row.lease_holder, "developer_instance": row.holder_instance, "project": row.project}
        text = f"ОТК: задача выполнена без изменения кода, PR не требуется. Подтвердил {reviewer}. {note}"
        event = await _write(db, row, "qa_required", data, text, reviewer, row.lease_holder)
        return {"status": NO_CODE, "revision": event.id}


async def pending(room: str, after: int = 0, *, review_only: bool = False, urgent_only=False,
                  reviewer=None, instance=None, cutoff=None, reservations=None) -> list[dict[str, Any]]:
    """The queue of the server, or of one `reviewer`: what he may take now and his own reserves."""
    states = ["qa_submitted", "qa_fallback", "qa_running"]
    if not reviewer and not review_only:
        states.append("qa_passed")
    fields = ("repo", "pr", "sha", "ci", "base", "tree")
    if review_only:
        fields += ("job", "run", "developer")
    now = utc_naive_now()
    items = []
    async with get_session() as db:
        who = await reviewer_of(db, reviewer, instance) if reviewer else None
        ids = select(func.max(Event.id)).where(Event.room == room, Event.kind.in_(KINDS)).group_by(Event.task_id)
        q = select(Event, Task).join(Task, (Task.room == Event.room) & (Task.task_id == Event.task_id)).where(
            Event.id.in_(ids), Event.kind.in_(states), visible(Event.room, Event.task_id),
            Task.lease_until > now,
            Task.status.in_(HELD_STATUSES)).order_by(Event.id).limit(30)
        if urgent_only:
            q = q.where((Task.priority == 0) | (Event.kind == "qa_running"))
        while rows := (await db.execute(q.where(Event.id > after))).all():
            labels = await attention_map(db, [row for _, row in rows], now)
            authors = await authors_of(db, [row for _, row in rows]) if who else {}
            for e, row in rows:
                after = e.id
                if row.project != e.data["project"] or _paused(row, labels[room, row.task_id]):
                    continue
                extra = {}
                manual = e.kind == "qa_fallback" and e.data.get("manual")
                if who:
                    mine = manual and reserved_by(e, who) and not reserve_over(e, now)
                    if (not (mine or free_for_person(e, now))
                            or await may_review(db, row, who, authors[row.task_id])):
                        continue
                    if mine:
                        extra["manual_until"] = reserved_until(e).isoformat() + "Z"
                elif e.kind == "qa_fallback" and not back_to_server(e, now):
                    if reservations is not None and row.priority == 0 and manual:
                        reservations.append(reserved_until(e))
                    continue
                ready = e.at + RESERVE if e.kind == "qa_fallback" else e.at
                if cutoff and row.priority != 0 and e.kind != "qa_running" and ready >= cutoff:
                    continue
                items.append({"revision": e.id, "task_id": e.task_id, "state": e.kind,
                              **{k: e.data.get(k) for k in fields}, **extra})
                if len(items) == 30:
                    return items
            if len(rows) < 30:
                break
    return items


async def _current(db, room, task_id, revision, kinds):
    row = await _locked(db, room, task_id)
    event = await latest(db, row) if row else None
    if not event:
        raise TaskBusy("По этой карточке нет сдачи в ОТК")
    if event.id != revision or event.kind not in kinds:
        raise TaskBusy(f"Состояние ОТК изменилось: сейчас {event.kind}, revision {event.id}")
    if (row.status not in HELD_STATUSES or not row.lease_holder or not row.lease_until
            or row.lease_until <= utc_naive_now()):
        raise TaskBusy("У карточки нет действующей аренды. Сдача сохранена: проверка продолжится, "
                       "когда исполнитель продлит карточку или её возьмёт другой")
    if row.project != event.data["project"]:
        raise TaskBusy("У карточки сменился проект, работу нужно сдать заново")
    await _guard(db, row)
    return row, event


async def take(room, task_id, revision, sha, reviewer, instance=None):
    async with get_session() as db:
        row, old = await _current(db, room, task_id, revision, ("qa_submitted", "qa_fallback", "qa_running"))
        who = await reviewer_of(db, reviewer, instance)
        await require_independent(db, row, who)
        if not free_for_person(old, utc_naive_now()):
            raise TaskBusy(f"Проверку уже взял {old.data.get('recipient') or WORKER}, резерв до "
                           f"{reserved_until(old):%H:%M} UTC. После этого срока её можно взять")
        if sha != old.data["sha"]:
            raise TaskBusy(f"Сдан другой SHA: {old.data['sha']}")
        if old.kind == "qa_submitted":
            row.lease_until = max(row.lease_until, utc_naive_now() + LEASE)
        # The run and the job of a failed automatic review stay behind: an expired reserve starts a new one.
        data = {**{k: old.data[k] for k in ("repo", "pr", "sha", "developer", "project")},
                "developer_instance": old.data.get("developer_instance"),
                "manual": True, "recipient": reviewer, "recipient_instance": who[1],
                "submission": old.data.get("submission", old.id), "ci": None, "tree": None, "base": None}
        event = await _write(db, row, "qa_fallback", data, "Ручная проверка на 20 минут", reviewer)
        return {"status": event.kind, "revision": event.id, "sha": sha, "urgent": row.priority == 0,
                "manual_until": reserved_until(event).isoformat() + "Z"}


async def _assigned(db, row, old, reviewer, instance, sha):
    """A late verdict counts while the revision is current: another reviewer would have changed it."""
    who = await reviewer_of(db, reviewer, instance)
    await require_independent(db, row, who)
    if not reserved_by(old, who):
        raise TaskBusy(f"Проверка записана на {old.data.get('recipient')}. Возьмите её через room_task_qa_take")
    if sha != old.data["sha"]:
        raise TaskBusy(f"Сдан другой SHA: {old.data['sha']}")
    return who


async def assignment(room, task_id, revision, reviewer, sha, instance=None):
    async with get_session() as db:
        row, old = await _current(db, room, task_id, revision, ("qa_fallback",))
        await _assigned(db, row, old, reviewer, instance, sha)
        return dict(old.data)


async def _server(db, room, task_id, revision):
    row, old = await _current(db, room, task_id, revision, ("qa_submitted", "qa_running", "qa_fallback"))
    if old.kind == "qa_fallback" and not back_to_server(old, utc_naive_now()):
        raise TaskBusy("Идёт ручная проверка")
    return row, old


async def start(room, task_id, revision, ci, base, tree, *, run=None, session=None, ci_span=None):
    """`run` is the engine event that performs the review. Without it the caller is the MCP worker.

    `ci_span` is the start and the end of the CI run as GitHub recorded them."""
    if not SHA.fullmatch(base) or (ci is not None and (ci <= 0 or not SHA.fullmatch(tree))):
        raise ValueError("Не подтверждена версия PR")
    async with _session(session) as db:
        row, old = await _server(db, room, task_id, revision)
        if old.kind == "qa_running" and old.data.get("job"):
            return old.id, old.data, ""
        if run is None and engine_takes(task_id, old.kind, old.data):
            raise TaskBusy("Новые проверки начинает движок департаментов")
        if old.kind == "qa_running" and old.at > utc_naive_now() - timedelta(minutes=5):
            raise TaskBusy("ОТК уже выполняется")
        data = {**old.data, "ci": ci, "base": base, "tree": tree, "submission": old.data.get("submission", old.id)}
        data.pop("manual", None)
        data.pop("recipient", None)
        data.pop("recipient_instance", None)
        data.pop("run", None)
        if run is not None:
            data["run"] = run
        data.pop("ci_span", None)
        if ci_span:
            data["ci_span"] = ci_span
        # The engine may need several turns for a long change, so it holds the lease like the submission did.
        row.lease_until = max(row.lease_until, utc_naive_now() + (RESERVE if run is None else LEASE))
        event = await _write(db, row, "qa_running", data, "Независимый ОТК")
        return event.id, data, f"{row.title}\n{await whole_step(db, row.room, row.task_id, row.next_action) or ''}"


async def running(room, task_id, run):
    """(revision, data, goal) of the review this engine event performs; None once the submission moved on.

    TaskBusy: the card is paused or waits for the owner, the review may go on later.
    """
    async with get_session() as db:
        row = await _locked(db, room, task_id)
        event = await latest(db, row) if row else None
        if (not event or event.kind != "qa_running" or event.data.get("run") != run
                or row.status not in HELD_STATUSES or not row.lease_holder
                or not row.lease_until or row.lease_until <= utc_naive_now() or row.project != event.data["project"]):
            return None
        await _guard(db, row)
        return event.id, dict(event.data), f"{row.title}\n{await whole_step(db, row.room, row.task_id, row.next_action) or ''}"


async def prior_verdict(room, task_id, repo, sha, developer):
    """The review this card already has for the SHA, unless its reviewer now holds the card.

    Technical refusals and reviews made before the CI check was required do not count.
    """
    async with get_session() as db:
        events = await db.scalars(select(Event).where(
            Event.room == room, Event.task_id == task_id, Event.kind.in_(("qa_passed", "qa_rejected")))
            .order_by(Event.id.desc()))
        for event in events:
            data = event.data or {}
            reviewer = data.get("reviewed_by") or data.get("reviewer")
            if (data.get("repo") == repo and data.get("sha") == sha and reviewer and reviewer != developer
                    and data.get("ci_status") and data.get("review")):
                return {"approved": event.kind == "qa_passed", "reason": data["review"], "reviewed_by": reviewer,
                        "carried_from": event.id}
    return None


async def note_ci(room, task_id, revision, run, conclusion, *, stuck=False):
    """Tell the developer once per SHA and kind of trouble. The submission keeps waiting: a rerun may turn green."""
    async with get_session() as db:
        row, event = await _server(db, room, task_id, revision)
        sha = event.data["sha"]
        told = await db.scalars(select(Event.data).where(
            Event.room == room, Event.task_id == task_id, Event.kind == "ci_failed", Event.agent == WORKER))
        if any((data or {}).get("sha") == sha and bool(data.get("stuck")) == stuck for data in told):
            return False
        text = (f"ОТК ждёт зелёный CI для {sha}. {conclusion}: "
                f"https://github.com/zapleoceo/{event.data['repo']}/actions/runs/{run}. "
                "Перезапустите CI или сдайте исправленный SHA.")
        await _write(db, row, "ci_failed", {"sha": sha, "run_id": run, "repo": event.data["repo"],
                                             **({"stuck": True} if stuck else {})}, text,
                     to=row.lease_holder)
        return True


async def reject_source(room, task_id, revision, reason, *, session=None):
    """Return a submission whose exact code cannot be read, without inventing a review."""
    async with _session(session) as db:
        row, old = await _server(db, room, task_id, revision)
        if old.data.get("job"):
            raise TaskBusy("ОТК уже проверяет версию")
        event = await _write(db, row, "qa_rejected", old.data, f"ОТК не прочитал код. {reason}",
                             to=row.lease_holder)
        return {"status": event.kind, "revision": event.id}


async def remember_job(room, task_id, revision, job, policy):
    async with get_session() as db:
        row, old = await _current(db, room, task_id, revision, ("qa_running",))
        event = await _write(db, row, "qa_running", {**old.data, "job": job, "policy": policy},
                             "ОТК ожидает результат Брокера")
        return {"status": event.kind, "revision": event.id}


async def instructions(room, tasks):
    if not tasks:
        return {}
    async with get_session() as db:
        ids = select(func.max(Event.id)).where(
            Event.room == room, Event.task_id.in_([t["task_id"] for t in tasks]),
            Event.kind.in_(KINDS)).group_by(Event.task_id)
        events = await db.scalars(select(Event).where(Event.id.in_(ids)))
        return {e.task_id: {"state": e.kind, "revision": e.id, "sha": (e.data or {}).get("sha"),
                            **({"no_code": True} if no_code(e) else {})}
                for e in events}


async def finish(room, task_id, revision, approved, reason, *, reviewer=WORKER, instance=None, evidence=None,
                 session=None):
    async with _session(session) as db:
        row, old = await _current(db, room, task_id, revision,
                                  ("qa_running",) if reviewer == WORKER else ("qa_fallback",))
        data = dict(old.data)
        if reviewer != WORKER:
            proof = evidence or {}
            _, data["reviewer_instance"] = await _assigned(db, row, old, reviewer, instance, proof.get("sha"))
            if (type(approved) is not bool or not proof.get("ci")
                    or proof.get("ci_status") not in ("success", "failure")
                    or approved and proof["ci_status"] != "success"
                    or data.get("ci") and data["ci"] != proof["ci"]
                    or data.get("base") and data["base"] != proof.get("base")):
                raise TaskBusy("Подтвердите CI и проверенную версию")
            data.update({k: proof[k] for k in ("ci", "ci_status", "base")})
        elif evidence:
            data.update(evidence)
        data["reviewer"] = reviewer
        ref = f"https://github.com/zapleoceo/{data['repo']}/pull/{data['pr']} {data['sha']}"
        if approved is None and data["ci"] is None:
            event = await _write(db, row, "qa_rejected", data, f"ОТК {ref}. Проверка модели не завершилась. {reason}",
                                 to=row.lease_holder)
        elif approved is None:
            recipient = "dot" if data["developer"] == "claude-duet" else "claude-duet"
            data["recipient"] = recipient
            text = (f"ОТК {ref}. Технический отказ: {reason}. Проверьте код и результат CI. "
                    "Ответьте room_task_qa_verdict по номеру события qa_fallback.")
            event = await _write(db, row, "qa_fallback", data, text, to=recipient)
        else:
            if not reason.strip():
                raise ValueError("Нужен результат проверки")
            data["review"] = redact_view(reason.strip())[:1500]
            result = "Принято" if approved else "Верните на доработку в этой же карточке"
            text = f"ОТК {ref}. {result}. {redact_view(reason.strip())[:1500]}"
            event = await _write(db, row, "qa_passed" if approved else "qa_rejected", data,
                                 text, reviewer, row.lease_holder)
        return {"status": event.kind, "revision": event.id}


async def delivery(room, task_id, revision, sha, merge, tree, ci, deploy, probe):
    async with get_session() as db:
        row, old = await _current(db, room, task_id, revision, ("qa_passed",))
        data = old.data
        if (sha != data["sha"] or tree != data["tree"] or ci != data["ci"] or deploy <= 0
                or not SHA.fullmatch(merge) or probe != 200):
            raise TaskBusy("Выпуск не совпадает с проверенной версией")
        url = "https://github.com/zapleoceo/" + data["repo"]
        text = (f"{url}/pull/{data['pr']} · ОТК {sha} · CI {url}/actions/runs/{ci} · "
                f"Прод {merge} · {url}/actions/runs/{deploy} · HTTP 200")
        event = await _write(db, row, "qa_deployed", {**data, "merge": merge, "deploy": deploy,
                             "http": probe}, text, to=row.lease_holder)
        return {"status": event.kind, "revision": event.id}
