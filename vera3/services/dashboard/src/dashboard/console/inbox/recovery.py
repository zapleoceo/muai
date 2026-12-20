"""Owner-only review of unprocessed historical inputs and exhausted retries."""
from __future__ import annotations

from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import String, cast, or_, select
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import jobs, repo
from dashboard.console.inbox.policy import CHANNELS, Row, linked_history, visible, work
from dashboard.console.studio_team import state as st


def _eligible(row: Row, chats: set[str]) -> bool:
    return visible(row) and not work(row, chats) and not linked_history(row)


def _reason(received: datetime, receipt: Row, job: Row, cutoff: str, status: str) -> str:
    if receipt.get("task_id") or (receipt and receipt.get("decision") != "pending"):
        return ""
    if job.get("manual_review"):
        return "Повторы исчерпаны. Нужна проверка источника или обработчика"
    if job.get("due") or job.get("state") in {"excluded", "existing", "decided"}:
        return ""
    if receipt.get("decision") == "pending" and not job:
        return "Нет итогового решения и задания для повтора"
    if not cutoff or received >= datetime.fromisoformat(cutoff):
        return ""
    if status != "done":
        return "До запуска нового разбора не завершилась обработка источника"
    if receipt or job:
        return "До запуска нового разбора не получено итоговое решение"
    return "Во время паузы не создано задание разбора"


async def backlog(before: int = 0) -> Row:
    cfg = await st.find("inbox", "config") or {}
    cutoff = (await st.find("inbox", "recovery") or {}).get("since", "")
    start = cfg.get("unified_since") or cfg.get("since") or cutoff
    if not start:
        return {"since": cutoff, "items": [], "more": False}
    r, j = aliased(Item), aliased(Item)
    key = cast(E.id, String)
    query = (select(E.id, j.body, r.body)
             .outerjoin(r, (r.kind == repo.RECEIPT) & (r.id == key))
             .outerjoin(j, (j.kind == jobs.INPUT) & (j.id == key))
             .where(E.source.in_(CHANNELS), E.triage_status != "hidden",
                    or_(r.id.is_(None), r.body["decision"].as_string() == "pending"),
                    or_(j.body["manual_review"].as_boolean().is_(True),
                        (r.body["decision"].as_string() == "pending") & j.id.is_(None),
                        (E.received_at < datetime.fromisoformat(cutoff or start))
                        & ((E.received_at >= datetime.fromisoformat(start)) | r.id.is_not(None) | j.id.is_not(None))
                        & j.body["due"].as_string().is_(None)
                        & (j.id.is_(None) | j.body["state"].as_string().in_(("specialist", "fallback", "manual")))))
             .order_by(E.id.desc()).limit(51))
    if before:
        query = query.where(E.id < before)
    async with get_session() as db:
        page = (await db.execute(query)).all()
    items = []
    if page:
        inputs = {row["id"]: row for row in await repo.events(ids=[p[0] for p in page])}
        chats = await repo.work_chats()
        linked = await repo.existing(list(inputs))
        for ident, job, receipt in page[:50]:
            row = inputs.get(ident)
            if not row or ident in linked or not _eligible(row, chats):
                continue
            reason = _reason(row["received_at"], receipt or {}, job or {}, cutoff, row["status"])
            if reason:
                items.append({"event_id": ident, "reason": reason,
                              "received_at": row["received_at"].isoformat(),
                              "can_retry": bool(cfg.get("enabled") and cfg.get("fast_dispatch"))})
    return {"since": cutoff, "items": items, "more": len(page) > 50,
            "next": page[49][0] if len(page) > 50 else None}


async def retry_one(event_id: int) -> Row:
    rows = await repo.events(ident=event_id)
    if not rows or not _eligible(rows[0], await repo.work_chats()) or await repo.existing([event_id]):
        raise HTTPException(404, "Входящее недоступно для повтора")
    row, key = rows[0], str(event_id)
    async with st.atomic():
        cfg = await st.find("inbox", "config") or {}
        if not cfg.get("enabled") or not cfg.get("fast_dispatch"):
            raise HTTPException(409, "Быстрый разбор приостановлен")
        cutoff = (await st.find("inbox", "recovery") or {}).get("since", "")
        receipt = await st.find(repo.RECEIPT, key) or {}
        job = await st.find(jobs.INPUT, key) or {}
        start = cfg.get("unified_since") or cfg.get("since") or cutoff
        if (not job and not receipt and (not start or row["received_at"] < datetime.fromisoformat(start))
                or not _reason(row["received_at"], receipt, job, cutoff, row["status"])):
            raise HTTPException(409, "Входящее уже в работе или имеет решение")
        now = jobs.stamp(utc_naive_now())
        await st.put(jobs.INPUT, key, {"state": "queued", "manual_retry": True,
                                       "at": job.get("at", now), "due": now})
    return {"queued": True}
