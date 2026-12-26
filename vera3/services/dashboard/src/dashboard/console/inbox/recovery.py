"""Owner-only review of unprocessed historical inputs and exhausted retries."""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import cast, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.clarification import is_answered
from vera_shared.inbox.wake import FAILED
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import history_scope, jobs, repo
from dashboard.console.inbox.policy import (
    Row,
    linked_history,
    skip_outcome,
    visible,
    work,
)
from dashboard.console.inbox.recovery_query import protected, unfinished_page
from dashboard.console.prompt_feedback import note_edit
from dashboard.console.studio_team import state as st

SETTLE_PAGE = 50
PAGE = 50
OWNER_CLOSED = "Владелец закрыл входящее без задачи."


def _eligible(row: Row, chats: set[str]) -> bool:
    return visible(row) and not work(row, chats) and not linked_history(row)


def _review(receipt: Row) -> bool:
    return bool(receipt.get("review") or receipt.get("dispatcher_reaction") == "needs_owner")


def _reason(received: datetime, receipt: Row, job: Row, cutoff: str, status: str) -> str:
    if (receipt.get("task_id") or receipt.get("tx_id") is not None or receipt.get("owner_action_id")
            or receipt.get("dispatcher_reaction") == "to_finance" or receipt.get("reaction") == "finance"):
        return ""
    if job.get("fence") and job.get("due", "") > jobs.stamp(utc_naive_now()):
        return ""
    if receipt.get("answer_unresolved"):
        return "Ответ получен, но применить его не удалось. Дальше разбирают DOT и Claude Duet"
    if (cutoff and received < datetime.fromisoformat(cutoff) and _review(receipt)
            and not receipt.get("clarification") and not job.get("tail") and not job.get("due")):
        return "Вопрос старого диспетчера остался без ответа"
    if receipt and receipt.get("decision") != "pending":
        return ""
    if job.get("state") == FAILED:
        return f"Автоматические повторы закончились: {job.get('failed_why') or 'причина не записана'}"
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


async def _settings() -> tuple[Row, str, str]:
    cfg = await st.find("inbox", "config") or {}
    cutoff = (await st.find("inbox", "recovery") or {}).get("since", "")
    return cfg, cutoff, cfg.get("unified_since") or cfg.get("since") or cutoff


async def _unfinished(page: list, cutoff: str, *, historical: bool = False) -> list[tuple[Row, Row, str]]:
    """The input, its receipt and the reason to show it, for rows of `unfinished_page` that still need a decision."""
    if not page:
        return []
    async with get_session() as db:
        if historical:
            denied = await history_scope.excluded(db, [ident for ident, _, _ in page])
        else:
            # A task can be archived or carry only the original key. Do not offer a duplicate.
            denied = await _linked_ids(db, {ident for ident, job, receipt in page if not job and not receipt})
    inputs = {row["id"]: row for row in await repo.events(ids=[p[0] for p in page if p[0] not in denied])}
    chats = await repo.work_chats()
    linked = await repo.existing(list(inputs))
    found = []
    for ident, job, receipt in page:
        row = inputs.get(ident)
        if row and ident not in linked and _eligible(row, chats) and (
                reason := _reason(row["received_at"], receipt or {}, job or {}, cutoff, row["status"])):
            found.append((row, receipt or {}, reason))
    return found


async def backlog(before: int = 0, *, historical: bool = False) -> Row:
    cfg, cutoff, start = await _settings()
    if not start:
        return {"since": cutoff, "items": [], "more": False}
    async with get_session() as db:
        page = (await db.execute(unfinished_page(cutoff, start, before=before, historical=historical, limit=PAGE + 1))).all()
    items = []
    for row, receipt, reason in await _unfinished(page[:PAGE], cutoff, historical=historical):
        final = bool(receipt.get("answer_unresolved"))
        items.append({"event_id": row["id"], "reason": reason, "final": final, "can_close": final,
                      "received_at": row["received_at"].isoformat(),
                      "can_retry": bool(not final and cfg.get("enabled") and cfg.get("fast_dispatch")
                                        and not cfg.get("fast_paused"))})
    return {"since": cutoff, "items": items, "more": len(page) > PAGE,
            "next": page[PAGE - 1][0] if len(page) > PAGE else None}


async def unfinished_ids(limit: int) -> tuple[set[int], bool]:
    """Every input `backlog` would list on its pages, read at once. `limit` counts the rows looked at.
    The flag says that rows beyond the limit were left out."""
    _, cutoff, start = await _settings()
    if not start:
        return set(), False
    async with get_session() as db:
        page = (await db.execute(unfinished_page(cutoff, start, limit=limit + 1))).all()
    return {row["id"] for row, _, _ in await _unfinished(page[:limit], cutoff)}, len(page) > limit


async def _has_card(event_id: int) -> bool:
    # The active list alone cannot protect an archived or cancelled obligation.
    async with st._use() as db:
        return await _linked(db, event_id)


async def _linked(db, event_id: int) -> bool:
    return bool(await _linked_ids(db, {event_id}))


async def _linked_ids(db, ids: set[int]) -> set[int]:
    """The inputs that a card names by its key or by a reference, whatever the state of the card."""
    if not ids:
        return set()
    keys = {f"vera-inbox-{ident}": ident for ident in ids}
    query = select(Task.task_id, Task.refs).where(Task.room == office_room())
    if db.get_bind().dialect.name == "postgresql":
        query = query.where(or_(Task.task_id.in_(keys), cast(Task.refs, JSONB).contains([{"kind": "event"}])))
    wanted, found = {str(ident): ident for ident in ids}, set()
    for task, refs in await db.execute(query):
        named = {str(ref.get("ref")) for ref in refs or [] if isinstance(ref, dict) and ref.get("kind") == "event"}
        found.update(wanted[ref] for ref in named & wanted.keys())
        if task in keys:
            found.add(keys[task])
    return found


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
            taken = await db.scalar(select(protected(key)))
            if tail and await history_scope.excluded(db, [event_id], lock=True):
                raise HTTPException(409, "Проект исключён из автоматического разбора истории")
        question = await st.find("inbox_clarification", key) or {}
        if (taken or await _has_card(event_id) or question and job.get("state") != FAILED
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
                                       "at": job.get("at", now), "due": now,
                                       **({"clarification": True} if is_answered(question, event_id) else {})})
        if not tail:
            await note_edit("retry", event_id=event_id)
    return {"queued": True}


async def guarded(db, event_id: int, receipt: Row) -> bool:
    """A card, a financial posting or an owner's resolution. Closing must not touch it."""
    return bool(receipt.get("task_id") or receipt.get("pm_preparing")
                or receipt.get("tx_id") is not None or receipt.get("owner_action_id")
                or receipt.get("dispatcher_reaction") == "to_finance" or receipt.get("reaction") == "finance"
                or await db.scalar(select(protected(str(event_id))))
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
                    j.body["state"].as_string().in_(("specialist", "fallback", "excluded", FAILED)),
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
