"""Внимание для набора задач: подтягивает вопросы, паузы и время захвата одним заходом.

Число запросов зависит только от числа частей `owner_block.key_parts`, не от карточек: из
событий база отдаёт по карточке последнюю паузу владельца и держателя, последний захват,
последнюю отсрочку и последнее слово о сдаче на проверку (`owner_block.last_events`), а не всю историю."""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import (
    RoomTaskAnswerRow,
    RoomTaskEventRow,
    RoomTaskQuestionRow,
    RoomTaskRow,
)
from vera_shared.office import pm_engine
from vera_shared.office.batch_stages import NOT_STARTED, Stage, batch_stages
from vera_shared.office.dispatcher_names import DISPATCHERS
from vera_shared.office.file_barrier import SHARED as FILES_SHARED
from vera_shared.office.pm_estimates import MISSING_ESTIMATE, pm_rows, shown_estimate
from vera_shared.office.question_route import jira_only
from vera_shared.office.revision_snapshot import Pair, Snapshot, read_snapshots
from vera_shared.office.wait_alert_routing import BoardWait, board_external_waits
from vera_shared.redact_view import redact_view
from vera_shared.room.attention import (
    BLOCKED,
    CANCELLED,
    DONE,
    IN_PROGRESS,
    LEASE_EXPIRED,
    NEEDS_OWNER,
    PAUSED,
    RECOVERY_HOLD,
    STALE_PROGRESS,
    UNASSIGNED,
    WAITING,
    Attention,
    BoardAction,
    BoardStage,
    attention,
    attention_dict,
    released_wait,
)
from vera_shared.room.claim_refusals import ACTION as CLAIM_REFUSED
from vera_shared.room.dependency_facts import dependency_facts
from vera_shared.room.executor_capacity import quota_only
from vera_shared.room.owner_block import (
    BY_OWNER,
    HOLDER_PAUSE,
    KEYS_PER_QUERY,
    OWNER_PAUSE,
    Key,
    LastEvent,
    folded_pauses,
    key_parts,
    last_events,
    of_keys,
    owner_wait,
    pause_slots,
    snooze_event,
    snooze_of,
)
from vera_shared.room.personal import is_personal
from vera_shared.room.qa_independence import LEASE as QA_LEASE
from vera_shared.room.qa_independence import RESERVE as QA_RESERVE
from vera_shared.room.release_wait import exact_release_report, release_ref
from vera_shared.room.review_guard import (
    SUBMISSIONS,
    VERIFICATION_SLOT,
    hand_in_news,
    handed_in,
    verification_event,
)
from vera_shared.room.task_view import task_dict
from vera_shared.room.work_start import BATCH
from vera_shared.timeutil import parse_iso_naive

CLAIMED, SNOOZE, HAND_IN = "claimed", "snooze", "hand_in"
_LATEST_QA = "latest_qa"
_LATEST_WAIT = "latest_wait"
_READY_TO_RELEASE = ("qa_passed", "qa_deployed")
_SHA = re.compile("[0-9a-f]{40}")
_SNAPSHOT_TTL = timedelta(minutes=15)
_ACTIVE_RUN = frozenset({"queued", "requested", "pending", "in_progress"})


def _qa_pr(row: RoomTaskRow, qa: LastEvent | None) -> Pair | None:
    if not qa or qa[1] == "qa_required" or is_personal(row):
        return None
    data = qa[3] or {}
    repo, pr, sha = data.get("repo"), data.get("pr"), data.get("sha")
    if (data.get("project") == row.project and isinstance(repo, str) and type(pr) is int and pr > 0
            and isinstance(sha, str) and _SHA.fullmatch(sha)):
        return repo, pr
    return None


def _head_changed(qa: LastEvent, snapshot: Snapshot | None) -> bool:
    if not snapshot or not snapshot.checked or snapshot.checked < qa[2]:
        return False
    sha = (qa[3] or {}).get("sha")
    head = (snapshot.facts or {}).get("sha")
    return bool(sha and head and sha != head)


def _fresh(snapshot: Snapshot | None, now: datetime) -> bool:
    return bool(snapshot and snapshot.checked and snapshot.attempted <= snapshot.checked
                and now - _SNAPSHOT_TTL <= snapshot.checked <= now)


def _confirmed_revert(facts: dict) -> bool:
    sha = facts.get("revert_sha")
    return bool(facts.get("release") == "unverified" and isinstance(sha, str) and _SHA.fullmatch(sha))


def _post_deploy_wait(row: RoomTaskRow, qa: LastEvent | None, snapshot: Snapshot | None) -> BoardWait | None:
    actor, until, reason = row.waiting_decision_owner, row.waiting_until, row.waiting_reason
    if not actor or owner_wait(row) or actor in (row.depends_on or ()) or not until or not reason:
        return None
    if not qa or qa[1] not in _READY_TO_RELEASE or not _qa_pr(row, qa):
        return None
    data = qa[3] or {}
    head = data.get("sha")
    if not isinstance(head, str) or not _SHA.fullmatch(head):
        return None
    facts = {}
    if snapshot and snapshot.checked and snapshot.checked >= qa[2]:
        facts = snapshot.facts or {}
    same_head = facts.get("sha") == head and facts.get("state") == "merged"
    if same_head and _confirmed_revert(facts):
        return None
    if qa[1] == "qa_deployed":
        merge, deploy = data.get("merge"), data.get("deploy")
        if (isinstance(merge, str) and _SHA.fullmatch(merge) and type(deploy) is int
                and deploy > 0 and data.get("http") == 200):
            return BoardWait(actor, until, reason, None)
    if same_head:
        deploy, tip = facts.get("deploy_run"), facts.get("tip")
        if (facts.get("release") == "deployed"
                and type(deploy) is int and deploy > 0 and isinstance(tip, str) and _SHA.fullmatch(tip)):
            return BoardWait(actor, until, reason, None)
    return None


def _pipeline(snapshot: Snapshot | None, now: datetime, expected: str | None,
              reviewed_at: datetime | None) -> tuple[BoardStage, str, BoardAction] | None:
    if not snapshot or not snapshot.checked:
        return None
    facts = snapshot.facts or {}
    head = facts.get("sha")
    if not isinstance(head, str) or not _SHA.fullmatch(head) or (expected and expected != head):
        return None
    if facts.get("state") == "merged" and _confirmed_revert(facts):
        if reviewed_at is not None and snapshot.checked < reviewed_at:
            return None
        if reviewed_at is None and not _fresh(snapshot, now):
            return None
        reason = "PR отменён в ветке выпуска"
        return "stuck", reason, {"role": "Разбор отката", "actor": pm_engine.PM,
                                 "availability": "configured", "condition": reason}
    if not _fresh(snapshot, now):
        return None
    if facts.get("state") == "merged":
        tip = facts.get("tip")
        if not isinstance(tip, str) or not _SHA.fullmatch(tip):
            return None
        stage: BoardStage = "release"
        kind, state = "CD", facts.get("release")
        run, activity = facts.get("deploy_run"), facts.get("deploy_activity")
    elif facts.get("state") in ("open", "draft"):
        stage = "check"
        kind, state = "CI", facts.get("ci")
        run, activity = facts.get("ci_run"), facts.get("ci_activity")
    else:
        return None
    if type(run) is not int or run <= 0 or not isinstance(activity, dict) or not activity.get("updated_at"):
        return None
    status = activity.get("status")
    if not isinstance(status, str):
        return None
    if state == "running" and status in _ACTIVE_RUN:
        reason = f"{kind} №{run} " + ("выполняется" if status == "in_progress" else "в очереди GitHub")
        return stage, reason, {"role": "CI/CD", "actor": None, "availability": "configured", "condition": reason}
    if state == "failed" and status == "completed" and activity.get("conclusion") not in (None, "success"):
        result = "истёк по тайм-ауту" if activity.get("conclusion") == "timed_out" else "завершился без успеха"
        reason = f"{kind} №{run} {result}"
        return "stuck", reason, {"role": "Разбор проверки", "actor": pm_engine.PM,
                                 "availability": "configured", "condition": reason}
    return None


def _board_stage(row: RoomTaskRow, att: Attention, now: datetime, marks: dict[str, LastEvent],
                 batch: Stage | None, snapshot: Snapshot | None, *,
                 awaits_release: bool, estimate_pending: bool) -> BoardStage:
    """Одна стадия для доски и списка агентов поверх исходного состояния карточки."""
    if att.state in (DONE, CANCELLED):
        return "done"
    if att.owner_paused or att.state == PAUSED:
        return "paused"
    if att.question_blocked or att.dependency_blocked:
        return "stuck"
    if att.state == NEEDS_OWNER or (owner_wait(row) and row.waiting_until is not None and row.waiting_reason):
        return "me"
    qa = marks.get(_LATEST_QA)
    if qa and qa[1] in _READY_TO_RELEASE:
        return "check" if _head_changed(qa, snapshot) else "release"
    if (qa and qa[1] in ("qa_submitted", "qa_running", "qa_fallback")) or handed_in(marks.get(HAND_IN)):
        return "check"
    if awaits_release and (not qa or qa[1] != "qa_rejected"):
        facts = (snapshot.facts or {}) if snapshot else {}
        return "release" if facts.get("ci") == "success" and facts.get("review") == "pass" else "check"
    if att.state == RECOVERY_HOLD:
        return "stuck"
    if (estimate_pending and row.status == "open" and not row.lease_holder
            and not row.waiting_decision_owner and row.waiting_reason == MISSING_ESTIMATE):
        return "new"
    if row.waiting_decision_owner or att.state == WAITING or row.waiting_until and row.waiting_until > now:
        return "waiting"
    if batch and batch.name in NOT_STARTED and att.state in (IN_PROGRESS, STALE_PROGRESS) and not row.waiting_until:
        return "stuck" if batch.overdue else "waiting"
    if att.state in (BLOCKED, LEASE_EXPIRED, STALE_PROGRESS) or row.waiting_until:
        return "stuck"
    if att.state == UNASSIGNED or not row.lease_holder:
        return "new"
    return "work"


def _fresh_wait_after_review(row: RoomTaskRow, now: datetime, marks: dict[str, LastEvent]) -> bool:
    """A current non-CI wait declared after review is a new condition, not old QA work."""
    wait, qa, handed = marks.get(_LATEST_WAIT), marks.get(_LATEST_QA), marks.get(HAND_IN)
    return bool(wait and row.waiting_until and row.waiting_until > now
                and (row.waiting_reason or "").strip() and not quota_only(row.waiting_reason)
                and not (wait[3] or {}).get("ci")
                and (qa is None or wait[0] > qa[0])
                and (not handed_in(handed) or wait[0] > handed[0]))


def _condition(text: str) -> str:
    clean = redact_view(text.strip())
    # Do not cut a card identifier before the reader-specific visibility filter.
    return clean if len(clean) <= 160 else "Подробная причина указана в карточке"


def _wait_summary(row: RoomTaskRow) -> str | None:
    for text in (row.next_action, row.waiting_reason):
        match = re.search(r"^\s*жд[её]т\s*:\s*([^\n]+)", text or "", re.I | re.M)
        if match:
            return _condition(match.group(1))
    return None


def _release_followup(data: dict, now: datetime) -> BoardAction | None:
    due = data.get("due")
    if not isinstance(due, str):
        return None
    try:
        deadline = parse_iso_naive(due)
    except (ValueError, OverflowError):
        return None
    when = f"{deadline:%d.%m %H:%M} UTC"
    timing = f"до {when}" if deadline > now else f"срок истёк {when}"
    if data["action"] == "release_review_reply":
        return {"role": "PM", "actor": None, "availability": "configured",
                "condition": f"Ответ получен. Сверить факты и выбрать следующий шаг ({timing})."}
    check = ("Сверить CI и фактическую версию в проде" if data["stage"] == "qa_passed"
             else "Проверить выполнение критериев приёмки в проде")
    reviewer = data.get("reviewer")
    if data.get("release_review") is True and isinstance(reviewer, str) and reviewer.strip():
        if deadline <= now:
            return {"role": "PM", "actor": None, "availability": "configured",
                    "condition": f"Срок проверки фактов истёк {when}. Уточнить результат проверки."}
        return {"role": "Проверка фактов", "actor": redact_view(reviewer.strip()),
                "availability": "reserved",
                "condition": f"{check} до {when}. Только проверка фактов, без выпуска и приёмки."}
    why = {"coordinator": "Координатор не на связи", "nobody": "Нет доступных координаторов",
           "pm": "Исполнителя нет, карточку ведёт PM на сервере"}.get(str(data.get("parked")))
    if why is None:
        return None
    return {"role": "PM", "actor": None, "availability": "configured",
            "condition": f"{why}. {check} ({timing})."}


async def _release_actions(s: AsyncSession, cards: dict[Key, RoomTaskRow],
                           candidates: dict[Key, LastEvent], now: datetime,
                           ) -> dict[Key, BoardAction]:
    """Check the most recent decision, including its lease fence, only for unattended releases."""
    actions = {}
    e = RoomTaskEventRow
    for part in key_parts(candidates):
        # Filter the author after the latest change: a newer decision cancels the old signal.
        # GitHub refreshes, refused claims and notes about shared files can arrive after a reminder without changing the assignment.
        latest = select(func.max(e.id)).where(
            of_keys(e.room, e.task_id, part), e.id > min(candidates[k][0] for k in part),
            e.kind != "heartbeat",
            or_(e.kind != "metadata_updated", e.agent != "office_dashboard",
                func.coalesce(e.data["action"].as_string(), "") != "git_revision_changed"),
            or_(e.kind != "watchdog_action",
                func.coalesce(e.data["action"].as_string(), "").not_in((CLAIM_REFUSED, FILES_SHARED))),
        ).group_by(e.room, e.task_id)
        query = select(e.room, e.task_id, e.id, e.fencing_token, e.data).where(
            e.id.in_(latest), e.kind == "watchdog_action",
            e.agent == "watchdog", e.source_kind == "service")
        for room, task_id, ident, fence, data in await s.execute(query):
            key = room, task_id
            qa = candidates.get(key)
            if (not qa or ident <= qa[0] or fence != cards[key].fencing_token
                    or not isinstance(data, dict) or data.get("stage") != qa[1]):
                continue
            if data.get("action") == "release_review_reply":
                if (qa[1] != "qa_passed" or type(data.get("qa_revision")) is not int
                        or data["qa_revision"] != qa[0]
                        or type(data.get("request_event_id")) is not int
                        or not qa[0] < data["request_event_id"] < ident
                        or type(data.get("reply_id")) is not int or data["reply_id"] <= 0):
                    continue
            elif data.get("action") != "pm_followup" or data.get("qa_revision", qa[0]) != qa[0]:
                continue
            if action := _release_followup(data, now):
                actions[key] = action
    return actions


def _board_action(row: RoomTaskRow, att: Attention, stage: BoardStage, now: datetime,
                  qa: LastEvent | None, snapshot: Snapshot | None, pending: bool) -> BoardAction | None:
    """Show an actual next role and only identify a person when the Room records one."""
    if stage == "done":
        return None
    held = row.lease_holder if row.lease_until and row.lease_until > now else None
    if stage == "paused":
        owner = "owner" if att.owner_paused else held
        return {"role": "Пауза", "actor": owner, "availability": "configured" if att.owner_paused
                else "leased" if held else "unknown", "condition": "Подтвердить продолжение"}
    if stage == "me" or (stage == "waiting" and att.question_with):
        actor = "owner" if stage == "me" else att.question_with
        return {"role": "Ответ", "actor": redact_view(actor), "availability": "configured", "condition": "Дать ответ"}
    if stage == "new" and pending:
        return {"role": "Подготовка", "actor": pm_engine.PM, "availability": "configured", "condition": MISSING_ESTIMATE}
    if stage == "check":
        data = (qa[3] or {}) if qa else {}
        if qa and qa[1] == "qa_fallback" and data.get("manual") and qa[2] + QA_RESERVE > now:
            actor = data.get("recipient")
            if isinstance(actor, str) and actor:
                return {"role": "ОТК", "actor": redact_view(actor), "availability": "reserved",
                        "condition": "Записать независимый вердикт по текущему SHA"}
        if qa and qa[1] == "qa_running" and qa[2] + QA_LEASE > now:
            return {"role": "ОТК", "actor": "Движок департаментов" if data.get("run") else "MCP ОТК",
                    "availability": "reserved",
                    "condition": "Проверить CI и записать независимый вердикт по текущему SHA"}
        return {"role": "ОТК", "actor": None, "availability": "unknown",
                "condition": "Повторно проверить изменившийся SHA" if qa and _head_changed(qa, snapshot)
                else "Проверить CI и записать независимый вердикт по текущему SHA"}
    if stage == "release":
        condition = "Подтвердить выпуск в прод и зафиксировать результат"
        if qa and qa[1] == "qa_deployed":
            condition = "Закрыть карточку и зафиксировать результат после выкладки"
        return {"role": "Координатор выпуска", "actor": None, "availability": "unknown", "condition": condition}
    timed = released_wait(row) and att.since == row.waiting_until
    reason = _condition(row.waiting_reason or "") if timed else None
    if stage == "waiting":
        actor = row.waiting_decision_owner or (row.responsible if timed else None)
        return {"role": "Ожидание", "actor": redact_view(actor) if actor else None,
                "availability": "configured" if actor else "unknown", "condition": reason or _wait_summary(row)}
    if stage == "stuck":
        actor = att.question_with or row.waiting_decision_owner or held or (row.responsible if timed else None)
        return {"role": "Разбор блокера", "actor": redact_view(actor) if actor else None,
                "availability": "leased" if actor and actor == held else "configured" if actor and timed else "unknown",
                "condition": reason}
    assigned = row.responsible
    if not held and (not assigned or assigned in DISPATCHERS):
        # A queued card has no executor. The PM role must coordinate assignment;
        # a legacy dispatcher label does not prove that somebody is actively selecting.
        return {"role": "Назначение PM", "actor": None, "availability": "unknown",
                "condition": "Требуется подбор исполнителя PM"}
    return {"role": "Исполнитель" if held else "Назначение", "actor": redact_view(held or assigned),
            "availability": "leased" if held else "configured", "condition": None}


async def _question_helpers(s: AsyncSession, cards: dict[tuple[str, str], RoomTaskRow],
                            ) -> dict[tuple[str, str], tuple[str, datetime | None]]:
    """Карточки, где ни один открытый вопрос не у владельца: у кого они и с какого времени Duet и Dot их не закрыли.

    Повтор уже был, а вопрос открыт. Сообщение «разбираюсь» его не закрывает."""
    q, mark, delivery = RoomTaskQuestionRow, aliased(ConsoleStudioItemRow), aliased(ConsoleStudioItemRow)
    found: dict[tuple[str, str], set[str]] = {}
    silent: dict[tuple[str, str], datetime] = {}
    for room, tid, asked_by, body, told in (await s.execute(
            select(q.room, q.task_id, q.asked_by, mark.body,
                   or_(pm_engine.confirmation().is_not(None), delivery.id.is_not(None)))
            .outerjoin(mark, pm_engine.mark_of(mark)).outerjoin(delivery, pm_engine.sent_to_owner(delivery))
            .where(q.room.in_({room for room, _ in cards}), q.task_id.in_([tid for _, tid in cards]), q.status == "open"))).all():
        if (room, tid) not in cards:  # чужая пара из IN по комнатам и номерам
            continue
        body = body or {}
        if (card := cards.get((room, tid))) and jira_only(card):
            found.setdefault((room, tid), set()).add(pm_engine.WITH_JIRA)
            continue
        found.setdefault((room, tid), set()).add(pm_engine.holder(body.get("state"), asked_by, told))
        if body.get(pm_engine.REPEATED):
            since = parse_iso_naive(body["at"])
            silent[room, tid] = min(silent.get((room, tid), since), since)
    return {key: (" и ".join(pm_engine.HELPERS[name] for name in sorted(names)), silent.get(key))
            for key, names in found.items() if pm_engine.WITH_OWNER not in names}


def attention_slots() -> dict[str, Any]:
    """Условия `last_events` для внимания: паузы, последний захват, последняя отсрочка и сдача на проверку.

    Для отсрочки берётся последнее из явной отсрочки владельца и его «Продолжить»: отчёты
    сторожа под условие не попадают и её не отменяют."""
    return {**pause_slots(), CLAIMED: RoomTaskEventRow.kind == "claimed", SNOOZE: snooze_event(),
            HAND_IN: hand_in_news()}


async def _first_question_marks(s: AsyncSession, part: list[Key],
                                ) -> tuple[dict[Key, datetime], dict[Key, datetime]]:
    """Самый ранний открытый вопрос и самый ранний ответ на ещё не подтверждённый вопрос."""
    q, mine = RoomTaskQuestionRow, set(part)
    asked_rows = (await s.execute(
        select(q.room, q.task_id, func.min(q.asked_at))
        .where(of_keys(q.room, q.task_id, part), q.status == "open")
        .group_by(q.room, q.task_id))).all()
    answered_rows = (await s.execute(
        select(q.room, q.task_id, func.min(RoomTaskAnswerRow.answered_at))
        .join(RoomTaskAnswerRow, RoomTaskAnswerRow.qid == q.qid)
        .where(of_keys(q.room, q.task_id, part), q.status == "answered")
        .group_by(q.room, q.task_id))).all()
    return ({(room, tid): at for room, tid, at in asked_rows if (room, tid) in mine},
            {(room, tid): at for room, tid, at in answered_rows if (room, tid) in mine})


async def _dependencies(s: AsyncSession, cards: dict[Key, RoomTaskRow], found: dict[Key, Attention],
                        pipeline_cards: set[Key]) -> set[Key]:
    """Queue eligibility requires done in the same room, even outside this page."""
    timed = {key for key, r in cards.items() if released_wait(r)
             and found[key].state in (UNASSIGNED, WAITING) and found[key].since == r.waiting_until
             and not found[key].question_with}
    pending = {key: {(r.room, dep) for dep in r.depends_on} for key, r in cards.items()
               if r.depends_on and (found[key].state == UNASSIGNED or r.waiting_decision_owner
                                    or key in pipeline_cards or key in timed)}
    statuses, cycles = await dependency_facts(s, cards, pending)
    unresolved: set[Key] = set()
    for key, deps in pending.items():
        left = [statuses.get(dep) for dep in deps if statuses.get(dep) != "done"]
        if not left:
            continue
        unresolved.add(key)
        reason = ("Циклическая зависимость задач" if key in cycles else
                  "Не найдена необходимая задача" if None in left else
                  "Необходимая задача отменена" if "cancelled" in left else None)
        broken = reason is not None
        if found[key].state != UNASSIGNED and (key not in timed or key in pipeline_cards and not broken):
            continue
        label = reason or (found[key].label_ru if key in timed
                           else f"Ждёт завершения других задач · {len(left)}")
        found[key] = replace(found[key], state=BLOCKED if broken else WAITING, label_ru=label,
                             dependency_blocked=broken)
    return unresolved


async def attention_map(s: AsyncSession, rows: list[RoomTaskRow],
                        now: datetime, *, for_display: bool = False,
                        latest_qa: dict[Key, LastEvent | None] | None = None) -> dict[tuple[str, str], Attention]:
    """Групповое чтение карточек и отдельно зависимостей за пределами страницы."""
    if not rows:
        return {}
    cards = {(r.room, r.task_id): r for r in rows}
    asked: dict[Key, datetime] = {}
    answered: dict[Key, datetime] = {}
    helpers: dict[Key, tuple[str, datetime | None]] = {}
    for part in key_parts(cards):
        first_asked, first_answered = await _first_question_marks(s, part)
        asked |= first_asked
        answered |= first_answered
        helpers |= await _question_helpers(s, {key: cards[key] for key in part})
    slots = attention_slots()
    if for_display or latest_qa is not None:
        slots[_LATEST_QA] = RoomTaskEventRow.kind.in_(("qa_required", *SUBMISSIONS))
    if for_display:
        slots[VERIFICATION_SLOT] = verification_event()
        slots[_LATEST_WAIT] = RoomTaskEventRow.kind == "waiting"
    last = await last_events(s, cards, slots)
    found: dict[Key, Attention] = {}
    pause_text: dict[int, Key] = {}
    for r in rows:
        key = (r.room, r.task_id)
        marks = last.get(key, {})
        if latest_qa is not None:
            latest_qa[key] = marks.get(_LATEST_QA)
        if for_display and (marker := marks.get(VERIFICATION_SLOT)):
            qa = marks.get(_LATEST_QA)
            if qa and marker[0] > qa[0] and (marker[3] or {}).get(VERIFICATION_SLOT, {}).get("qa_revision") == str(qa[0]):
                marks.pop(_LATEST_QA)
            else:
                marks.pop(VERIFICATION_SLOT)
        folded = folded_pauses(marks)
        claim = marks.get(CLAIMED)
        found[key] = attention(
            r, now, open_question_at=asked.get(key),
            question_with=helpers.get(key, (None, None))[0],
            question_silent_since=helpers.get(key, (None, None))[1],
            paused=any(folded.values()), owner_paused=folded[BY_OWNER],
            snoozed_until=snooze_of(marks.get(SNOOZE)),
            claimed_at=claim[2] if claim else None,
            answered_at=answered.get(key),
            in_review=r.status == "blocked" and handed_in(marks.get(HAND_IN)))
        att = found[key]
        if for_display and (att.owner_paused or att.state == PAUSED):
            # The reason belongs to the current pause, never a resumed or superseded one.
            mark = None
            if att.owner_paused:
                mark = marks.get(SNOOZE if att.snoozed_until else OWNER_PAUSE)
            elif not (r.waiting_reason or "").strip():
                mark = marks.get(HOLDER_PAUSE)
            if mark:
                reason = (mark[3] or {}).get("reason")
                if isinstance(reason, str) and reason.strip():
                    found[key] = replace(att, pause_reason=redact_view(reason))
                else:
                    pause_text[mark[0]] = key
        if claim and (claim[3] or {}).get(BATCH):
            found[key] = replace(found[key], batched=True)
    # Older and holder pause events have their reason in text rather than data.reason.
    ids = list(pause_text)
    for start in range(0, len(ids), KEYS_PER_QUERY):
        records = await s.execute(select(RoomTaskEventRow.id, RoomTaskEventRow.text)
                                  .where(RoomTaskEventRow.id.in_(ids[start:start + KEYS_PER_QUERY])))
        for event_id, text in records:
            if text:
                key = pause_text[event_id]
                found[key] = replace(found[key], pause_reason=redact_view(text))
    # Supervision must still reconcile deadlines even when a dependency is missing.
    if for_display:
        batched = {key for key, details in found.items() if details.batched}
        stages = await batch_stages(s, batched, now) if batched else {}
        reviewed = {key: pr for key, row in cards.items() if (pr := _qa_pr(row, last.get(key, {}).get(_LATEST_QA)))}
        release = {key: (pr.repo.split("/", 1)[1], pr.number) for key, row in cards.items() if (pr := release_ref(row)) and not last.get(key, {}).get(VERIFICATION_SLOT)}
        reported: dict[Key, tuple[Pair, str]] = {}
        for key, row in cards.items():
            if (key not in release and key not in reviewed and not last.get(key, {}).get(VERIFICATION_SLOT)
                    and (binding := exact_release_report(row))):
                ref, sha = binding
                reported[key] = ((ref.repo.split("/", 1)[1], ref.number), sha)
        unresolved = await _dependencies(s, cards, found, set(release) | set(reviewed) | set(reported))
        pairs = set(release.values()) | set(reviewed.values()) | {pair for pair, _ in reported.values()}
        snapshots = await read_snapshots(s, pairs)
        followups: dict[Key, LastEvent] = {}
        pm = await pm_rows(s, rows)
        for key, row in cards.items():
            batch = stages.get(key)
            report = reported.get(key)
            current = release.get(key) or reviewed.get(key) or (report[0] if report else None)
            snapshot = snapshots.get(reviewed.get(key) or current) if current else None
            att = found[key]
            brief = pm.get(key, {})
            # A verified CI source hold keeps its claim gate, but no second brief is being prepared.
            pending = brief.get("estimate_pending") is True and not brief.get("ci_source_task_id")
            stage = _board_stage(row, att, now, last.get(key, {}), batch, snapshot,
                                 awaits_release=key in release, estimate_pending=pending)
            qa = last.get(key, {}).get(_LATEST_QA)
            clear = (key not in unresolved and not att.question_with and not row.pending_handoff_to
                     and att.state not in (BLOCKED, RECOVERY_HOLD))
            wait = (
                _post_deploy_wait(row, qa, snapshot)
                if stage == "release" and key not in release and clear else None
            )
            if wait:
                stage = "waiting"
            action = _board_action(row, att, stage, now, qa, snapshot, pending)
            if last.get(key, {}).get(VERIFICATION_SLOT) and stage in ("new", "work") and action:
                action = {**action, "condition": "Фактическая проверка уже выпущенного результата; без нового выпуска"}
            reported_work = report and stage in ("new", "work", "stuck")
            pipeline = None
            if current and clear and (stage in ("check", "release") or reported_work):
                expected = report[1] if report else None
                reviewed_at = None
                if qa and current == reviewed.get(key):
                    expected = (qa[3] or {}).get("sha")
                    reviewed_at = qa[2]
                if pipeline := _pipeline(snapshots.get(current), now, expected, reviewed_at):
                    stage, label, action = pipeline
                    att = replace(att, state=BLOCKED if stage == "stuck" else WAITING, label_ru=label)
            # A later holder wait survives release of the lease. A genuinely active/failed
            # pipeline or an explicit PR wait still belongs to CI/CD, not external waiting.
            if (not pipeline and stage in ("check", "release") and key not in release and clear
                    and att.state in (WAITING, UNASSIGNED) and _fresh_wait_after_review(row, now, last.get(key, {}))):
                stage = "waiting"
                action = _board_action(row, att, stage, now, qa, snapshot, pending)
            if (stage == "release" and clear and not pipeline and key in reviewed
                    and qa and qa[1] in _READY_TO_RELEASE and not row.waiting_decision_owner
                    and not (row.lease_holder and row.lease_until and row.lease_until > now)):
                followups[key] = qa
            found[key] = replace(att, board_stage=stage, batch_stage=batch,
                                 board_action=action, board_wait=wait,
                                 estimate_pending=pending, pm_work_estimate=shown_estimate(brief))
        for key, decision in (await _release_actions(s, cards, followups, now)).items():
            found[key] = replace(found[key], board_action=decision)
        candidates = {key: row for key, row in cards.items()
                      if found[key].board_stage == "new" and found[key].state == UNASSIGNED
                      and not found[key].estimate_pending and not found[key].owner_paused
                      and row.status == "open" and not row.lease_holder and not row.auto_pickup
                      and not row.pending_handoff_to and not row.waiting_reason and row.responsible
                      and not is_personal(row)}
        for key, wait in (await board_external_waits(s, candidates)).items():
            waiting_action: BoardAction = {"role": "Ожидание", "actor": redact_view(wait.actor),
                                           "availability": "configured", "condition": _wait_summary(cards[key])}
            found[key] = replace(found[key], board_stage="waiting", board_action=waiting_action, board_wait=wait)
    return found


async def actionable_leases(s: AsyncSession, rows: list[RoomTaskRow],
                            now: datetime, epoch: int) -> list[RoomTaskRow]:
    waiting = [row for row in rows if row.holder_epoch == epoch and not row.pending_handoff_to
               and row.waiting_until and row.waiting_until > now]
    states = await attention_map(s, waiting, now)
    parked = {key for key, state in states.items() if state.state == WAITING}
    return [row for row in rows if (row.room, row.task_id) not in parked]


async def tasks_with_attention(s: AsyncSession, rows: list[RoomTaskRow],
                               now: datetime) -> list[dict[str, Any]]:
    amap = await attention_map(s, rows, now, for_display=True)
    return [{**task_dict(r), "attention": attention_dict(amap[(r.room, r.task_id)])}
            for r in rows]
