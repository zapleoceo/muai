"""Owner-only review of unprocessed historical inputs and exhausted retries."""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import BigInteger, String, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow as Mirror
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import history_scope, jobs, repo
from dashboard.console.inbox.policy import (
    CHANNELS,
    Row,
    linked_history,
    skip_outcome,
    visible,
    work,
)
from dashboard.console.prompt_feedback import note_edit
from dashboard.console.studio_team import state as st

SETTLE_PAGE = 50
OWNER_CLOSED = "Владелец закрыл входящее без задачи."


def _eligible(row: Row, chats: set[str]) -> bool:
    return visible(row) and not work(row, chats) and not linked_history(row)


def _review(receipt: Row) -> bool:
    return bool(receipt.get("review") or receipt.get("dispatcher_reaction") == "needs_owner")


def _protected(key):
    # Never overwrite a financial posting, owner's resolution, or an existing assignment.
    return select(Mirror.id).where(
        Mirror.source_kind == "event", Mirror.source_ref == key,
        or_(Mirror.tx_id.is_not(None), Mirror.task_id.is_not(None), Mirror.owner_action_id.is_not(None),
            Mirror.status == "closed", Mirror.reaction.in_(("to_finance", "expected")))).exists()


def _reason(received: datetime, receipt: Row, job: Row, cutoff: str, status: str) -> str:
    if (receipt.get("task_id") or receipt.get("tx_id") is not None or receipt.get("owner_action_id")
            or receipt.get("dispatcher_reaction") == "to_finance" or receipt.get("reaction") == "finance"):
        return ""
    if job.get("fence") and job.get("due", "") > jobs.stamp(utc_naive_now()):
        return ""
    if receipt.get("answer_unresolved"):
        return "Ответ получен, но применить его не удалось. Откройте входящее и создайте карточку"
    if (cutoff and received < datetime.fromisoformat(cutoff) and _review(receipt)
            and not receipt.get("clarification") and not job.get("tail") and not job.get("due")):
        return "Вопрос старого диспетчера остался без ответа"
    if receipt and receipt.get("decision") != "pending":
        return ""
    if job.get("manual_review"):
        return "Разбор задержан. Проверьте источник или обработчик"
    if job.get("due") or job.get("state") in {"excluded", "existing", "decided"}:
        return ""
    if receipt.get("decision") == "pending" and not job:
        return "Нет итогового решения и задания для повтора"
    if (cutoff and received >= datetime.fromisoformat(cutoff) and not receipt and not job
            and received <= utc_naive_now() - timedelta(minutes=2)):
        return "Входящее без задания на разбор и без решения более двух минут"
    if not cutoff or received >= datetime.fromisoformat(cutoff):
        return ""
    if status != "done":
        return "До запуска нового разбора не завершилась обработка источника"
    if receipt or job:
        return "До запуска нового разбора не получено итоговое решение"
    return "Во время паузы не создано задание разбора"


def item_event_id(item):
    """The key as events.id, NULL for any other text. Lets a query start from the few studio rows."""
    # The studio key is shared with other tools. Never cast arbitrary text to bigint.
    digits = func.ltrim(item.id, "-")
    valid = item.id.regexp_match(r"^-?[0-9]{1,19}$") & (
        (func.length(digits) < 19)
        | (digits <= case((item.id.startswith("-"), "9223372036854775808"), else_="9223372036854775807"))
    )
    return cast(case((valid, item.id)), BigInteger)


def _candidates(start: datetime, stop: datetime):
    """An event without a receipt or job is eligible only in the pause window."""
    keys = select(item_event_id(Item).label("event_id")).where(Item.kind.in_((repo.RECEIPT, jobs.INPUT)))
    # UNION collapses overlaps between jobs, receipts and the pause before pagination.
    return keys.union(select(E.id).where(E.received_at >= start, E.received_at < stop)).subquery()


async def backlog(before: int = 0, *, historical: bool = False) -> Row:
    cfg = await st.find("inbox", "config") or {}
    cutoff = (await st.find("inbox", "recovery") or {}).get("since", "")
    start = cfg.get("unified_since") or cfg.get("since") or cutoff
    if not start:
        return {"since": cutoff, "items": [], "more": False}
    r, j = aliased(Item), aliased(Item)
    key = cast(E.id, String)
    review = or_(r.body["review"].as_boolean().is_(True),
                 r.body["dispatcher_reaction"].as_string() == "needs_owner")
    # The attempts are spent and nothing is scheduled. Only the owner can finish such an input.
    unresolved = r.body["answer_unresolved"].as_boolean().is_(True)
    boundary = datetime.fromisoformat(cutoff or start)
    stop = utc_naive_now() - timedelta(minutes=2)
    candidates = _candidates(datetime.fromisoformat(start), boundary if historical or not cutoff else max(boundary, stop))
    query = (select(E.id, j.body, r.body)
             .join(candidates, candidates.c.event_id == E.id)
             .outerjoin(r, (r.kind == repo.RECEIPT) & (r.id == key))
             .outerjoin(j, (j.kind == jobs.INPUT) & (j.id == key))
             .where(E.source.in_(CHANNELS), E.triage_status != "hidden",
                    ~_protected(key), r.body["task_id"].as_string().is_(None),
                    or_(unresolved,
                        ~select(Item.id).where(Item.kind == "inbox_clarification", Item.id == key).exists()),
                    or_(r.id.is_(None), r.body["decision"].as_string() == "pending", review),
                    or_(unresolved, j.body["manual_review"].as_boolean().is_(True),
                        (E.received_at >= boundary) & (E.received_at < stop)
                        & (E.occurred_at >= stop - timedelta(days=7))
                        & r.id.is_(None) & j.id.is_(None),
                        (r.body["decision"].as_string() == "pending") & j.id.is_(None),
                        (E.received_at < datetime.fromisoformat(cutoff or start))
                        & review
                        & r.body["clarification"].as_boolean().is_not(True),
                        (E.received_at < datetime.fromisoformat(cutoff or start))
                        & ((E.received_at >= datetime.fromisoformat(start)) | r.id.is_not(None) | j.id.is_not(None))
                        & j.body["due"].as_string().is_(None)
                        & (j.id.is_(None) | j.body["state"].as_string().in_(("specialist", "fallback", "manual")))))
             .order_by(E.id.desc()).limit(51))
    if historical:
        query = query.where(E.received_at < datetime.fromisoformat(cutoff or start),
                            j.body["manual_review"].as_boolean().is_not(True),
                            j.body["tail"].as_boolean().is_not(True),
                            r.body["clarification"].as_boolean().is_not(True))
    if before:
        query = query.where(E.id < before)
    async with get_session() as db:
        page = (await db.execute(query)).all()
        denied = await history_scope.excluded(db, [p[0] for p in page[:50]]) if historical and page else set()
        # A task can be archived or carry only the original key. Do not offer a duplicate.
        if not historical:
            for ident, job, receipt in page[:50]:
                if not job and not receipt and await _linked(db, ident):
                    denied.add(ident)
    items = []
    if page:
        inputs = {row["id"]: row for row in await repo.events(ids=[p[0] for p in page[:50] if p[0] not in denied])}
        chats = await repo.work_chats()
        linked = await repo.existing(list(inputs))
        for ident, job, receipt in page[:50]:
            row = inputs.get(ident)
            if not row or ident in linked or not _eligible(row, chats):
                continue
            reason = _reason(row["received_at"], receipt or {}, job or {}, cutoff, row["status"])
            if reason:
                final = bool((receipt or {}).get("answer_unresolved"))
                items.append({"event_id": ident, "reason": reason, "final": final, "can_close": final,
                              "received_at": row["received_at"].isoformat(),
                              "can_retry": bool(not final and cfg.get("enabled") and cfg.get("fast_dispatch")
                                                and not cfg.get("fast_paused"))})
    return {"since": cutoff, "items": items, "more": len(page) > 50,
            "next": page[49][0] if len(page) > 50 else None}


async def _has_card(event_id: int) -> bool:
    # The active list alone cannot protect an archived or cancelled obligation.
    async with st._use() as db:
        return await _linked(db, event_id)


async def _linked(db, event_id: int) -> bool:
    query = select(Task.task_id, Task.refs).where(Task.room == office_room())
    key = f"vera-inbox-{event_id}"
    if db.get_bind().dialect.name == "postgresql":
        refs = cast(Task.refs, JSONB)
        return bool(await db.scalar(query.where(or_(
            Task.task_id == key, refs.contains([{"kind": "event", "ref": str(event_id)}]),
            refs.contains([{"kind": "event", "ref": event_id}]))).limit(1)))
    return any(task == key or any(isinstance(ref, dict) and ref.get("kind") == "event"
               and str(ref.get("ref")) == str(event_id) for ref in refs or []) for task, refs in await db.execute(query))


async def retry_one(event_id: int, *, tail: bool = False) -> Row:
    rows = await repo.events(ident=event_id)
    if not rows or not _eligible(rows[0], await repo.work_chats()) or await repo.existing([event_id]):
        raise HTTPException(404, "Входящее недоступно для повтора")
    row, key = rows[0], str(event_id)
    async with st.atomic():
        cfg = await st.find("inbox", "config") or {}
        if not cfg.get("enabled") or not cfg.get("fast_dispatch") or cfg.get("fast_paused"):
            raise HTTPException(409, "Быстрый разбор приостановлен")
        cutoff = (await st.find("inbox", "recovery") or {}).get("since", "")
        receipt = await st.find(repo.RECEIPT, key) or {}
        job = await st.find(jobs.INPUT, key) or {}
        async with st._use() as db:
            protected = await db.scalar(select(_protected(key)))
            if tail and await history_scope.excluded(db, [event_id], lock=True):
                raise HTTPException(409, "Проект исключён из автоматического разбора истории")
        if (protected or await _has_card(event_id) or await st.find("inbox_clarification", key)
                or (tail and (not cutoff or row["received_at"] >= datetime.fromisoformat(cutoff)
                              or job.get("tail") or job.get("manual_review")))):
            raise HTTPException(409, "Повтор недоступен")
        start = cfg.get("unified_since") or cfg.get("since") or cutoff
        if (not job and not receipt and cutoff and row["received_at"] >= datetime.fromisoformat(cutoff)
                and row["at"] < utc_naive_now() - timedelta(days=7)):
            raise HTTPException(409, "Архивное событие не подлежит повтору")
        if (not job and not receipt and (not start or row["received_at"] < datetime.fromisoformat(start))
                or not _reason(row["received_at"], receipt, job, cutoff, row["status"])):
            raise HTTPException(409, "Входящее уже в работе или имеет решение")
        now = jobs.stamp(utc_naive_now())
        if _review(receipt):
            await st.put(repo.RECEIPT, key, {**receipt, "decision": "pending", "review": False})
        await st.put(jobs.INPUT, key, {"state": "queued", "manual_retry": not tail, "tail": tail,
                                       "at": job.get("at", now), "due": now})
        if not tail:
            await note_edit("retry", event_id=event_id)
    return {"queued": True}


async def guarded(db, event_id: int, receipt: Row) -> bool:
    """A card, a financial posting or an owner's resolution. Closing must not touch it."""
    return bool(receipt.get("task_id") or receipt.get("pm_preparing")
                or receipt.get("tx_id") is not None or receipt.get("owner_action_id")
                or receipt.get("dispatcher_reaction") == "to_finance" or receipt.get("reaction") == "finance"
                or await db.scalar(select(_protected(str(event_id))))
                or await _linked(db, event_id))


def closed(receipt: Row, reason: str, **fields) -> Row:
    """The final "no task" receipt. The owner's answer stays only in its question row."""
    dropped = {"answer_unresolved", "dispatcher_reaction", "question"}
    clean = {k: v for k, v in receipt.items() if k not in dropped}
    return {**clean, "decision": "memory", "reason": reason, "review": False, "clarification": True,
            "reaction": "memory", "dispatcher_reaction": "no_action", **fields}


async def close_without_task(event_id: int) -> Row:
    """Owner's "Закрыть без задачи" for an input whose answer could not be applied. No model call."""
    rows = await repo.events(ident=event_id)
    if not rows or not _eligible(rows[0], await repo.work_chats()) or await repo.existing([event_id]):
        raise HTTPException(404, "Входящее недоступно")
    row, key = rows[0], str(event_id)
    async with st.atomic(), st._use() as db:
        cutoff = (await st.find("inbox", "recovery") or {}).get("since", "")
        # Same lock order as the answer writer: job, event, question, receipt.
        job = await st.find(jobs.INPUT, key) or {}
        event = await db.get(E, event_id, with_for_update=True)
        question = await st.find("inbox_clarification", key) or {}
        receipt = await st.find(repo.RECEIPT, key) or {}
        if receipt.get("owner_closed") and receipt.get("decision") == "memory":
            return {"closed": True}
        if (not event or event.triage_status == "hidden"
                or job.get("due") or job.get("fence") or job.get("revisit")
                or question.get("status") == "open" or not receipt.get("answer_unresolved")
                or not _reason(row["received_at"], receipt, job, cutoff, row["status"])
                or await guarded(db, event_id, receipt)):
            raise HTTPException(409, "Закрыть без задачи нельзя")
        await st.put(repo.RECEIPT, key, closed(receipt, OWNER_CLOSED, owner_closed=True))
    return {"closed": True}


async def settle_skipped(before: str = "") -> str:
    """Finish provisional receipts that no queue will revisit. No model call, no history replay.

    Returns the cursor of the next page, empty after the last one: rows that must stay pending
    may fill a page and must not hide older ones."""
    r, j = aliased(Item), aliased(Item)
    query = (select(j.id).join(r, (r.kind == repo.RECEIPT) & (r.id == j.id))
             .where(j.kind == jobs.INPUT, j.body["due"].as_string().is_(None),
                    j.body["state"].as_string().in_(("specialist", "fallback", "excluded")),
                    r.body["decision"].as_string() == "pending", r.body["task_id"].as_string().is_(None))
             .order_by(j.id.desc()).limit(SETTLE_PAGE + 1))
    if before:
        query = query.where(j.id < before)
    async with st._use() as db:
        keys = list(await db.scalars(query))
    page = keys[:SETTLE_PAGE]
    ids = [int(key) for key in page if key.isdigit()]
    if ids:
        chats = await repo.work_chats()
        rows = {row["id"]: row for row in await repo.events(ids=ids)}
        for ident in ids:
            if outcome := skip_outcome(rows.get(ident), chats):
                await jobs.settle(ident, outcome)
    return page[-1] if len(keys) > SETTLE_PAGE else ""


async def recover_one() -> bool:
    """One common time slot across replicas. Live traffic keeps priority."""
    marker = await st.find("inbox", "recovery")
    now = utc_naive_now()
    if not marker or marker.get("next", "") > jobs.stamp(now):
        return False
    cfg = await st.find("inbox", "config") or {}
    if not cfg.get("enabled") or not cfg.get("fast_dispatch") or cfg.get("fast_paused"):
        return False
    async with get_session() as db:
        busy = await db.scalar(select(Item.id).where(Item.kind == jobs.INPUT,
                               Item.body["due"].as_string() <= jobs.stamp(now)).limit(1))
    # A continuous stream may postpone archive replay, never the reconciliation of
    # decisions that require no handler. Preserve the archive cursor while busy.
    page = ({"items": [], "next": marker.get("before", 0)} if busy else
            await backlog(marker.get("before", 0), historical=True))
    candidate = next(iter(page["items"]), None)
    cursor = candidate["event_id"] if candidate else page.get("next") or 0
    async with st.atomic():
        if marker != await st.find("inbox", "recovery"):
            return False
        settled = await settle_skipped(marker.get("settle_before", ""))
        await st.put("inbox", "recovery", {**marker, "before": cursor, "settle_before": settled,
                     "next": jobs.stamp(now + timedelta(seconds=60 if busy or cursor or settled else 600))})
        if candidate:
            try:
                await retry_one(cursor, tail=True)
                return True
            except HTTPException as exc:
                if exc.status_code not in (404, 409):
                    raise
    return False
