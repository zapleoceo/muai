"""A long outage of the models is one card for DOT and Claude Duet. It closes by itself when the models answer again."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import jobs
from vera_shared.inbox.limits import why
from vera_shared.inbox.read_policy import Row
from vera_shared.inbox.routing import (
    CONTEXT_OUTAGE,
    LOW_CONFIDENCE,
    OUTAGES,
    SECOND_OUTAGE,
)
from vera_shared.inbox.runtime_rapid.handover import PRIVATE
from vera_shared.inbox.wake import FAILED, TRIAGE, wake
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.room import task_open
from vera_shared.room.task_cancel import FINAL_STATUSES, apply_cancel

from dashboard.console.inbox import failed
from dashboard.console.studio_team import state as st

KEY = ("inbox", "model_outage")
# Longer than the longest pause between two passes of a waiting input.
SILENCE = timedelta(minutes=25)
AGENT = "office_dashboard"


def _at(value: object) -> datetime | None:
    return datetime.fromisoformat(value).replace(tzinfo=None) if isinstance(value, str) else None


def _answered(receipt: Row) -> bool:
    """A model gave a verdict, sure or not."""
    by = str(receipt.get("dispatcher_by") or "")
    return by.startswith("queue:") or by in (LOW_CONFIDENCE, SECOND_OUTAGE)


def _silent(receipt: Row) -> bool:
    return receipt.get("decision") == "pending" and (
        receipt.get("dispatcher_by") in OUTAGES or receipt.get("fallback") == "TimeoutError")


async def _recent(db: AsyncSession, now: datetime) -> dict[str, Row]:
    """The receipts of the last passes. A repeated input writes its receipt on each pass."""
    rows = await db.execute(select(InboxItemRow.source_ref, InboxItemRow.kv_receipt).where(
        InboxItemRow.updated_at >= now - SILENCE, InboxItemRow.source_kind == "event"))
    return {key: receipt for key, receipt in rows if receipt}


async def _waiting(db: AsyncSession, keys: list[str], now: datetime) -> int:
    """How many inputs wait for the models, 0 while none of them has waited long enough."""
    since = [body.get("retry_since") or "" for body in await db.scalars(select(Item.body).where(
        Item.kind == jobs.INPUT, Item.id.in_(keys))) if body.get("state") == "fallback"]
    return len(since) if any(at and at <= jobs.stamp(now - SILENCE) for at in since) else 0


async def _open(db: AsyncSession, now: datetime, waiting: int, receipts: list[Row]) -> None:
    causes = Counter("переписку не удалось прочитать" if receipt.get("dispatcher_by") == CONTEXT_OUTAGE
                     else "модель не отвечает" for receipt in receipts)
    key = f"vera-model-outage-{now:%Y%m%d-%H%M%S}"
    minutes = int(SILENCE.total_seconds() // 60)
    await task_open.open_in_session(
        db, room=office_room(), task_id=key, agent=AGENT, title="Входящие не разбираются: нет ответа модели",
        project=PRIVATE, priority=1, auto_pickup=True, responsible=SERVER_DISPATCHER,
        next_action=f"Уже {minutes} минут нет ни одного решения по входящим, ждут: {waiting}. "
                    f"Причины: {'; '.join(f'{name}: {n}' for name, n in causes.most_common())}. "
                    "Проверить очередь Брокера и поиск. Входящие повторяются сами, по одному их разбирать не нужно. "
                    "Когда модель ответит, карточка закроется сама. Владельцу передавать только то, что без него не решить.")
    await st.put(*KEY, {"task_id": key, "opened": jobs.stamp(now)})


async def _close(db: AsyncSession, task_id: str) -> None:
    await st.put(*KEY, {})
    task = await db.get(Task, (office_room(), task_id), with_for_update=True)
    if task and task.status not in FINAL_STATUSES:
        await apply_cancel(db, task, agent=AGENT, fencing_token=task.fencing_token,
                           reason="Модель снова отвечает, разбор входящих продолжен.")


def spent(item: Row) -> bool:
    """An input whose attempts ended because the models were silent."""
    return item["stage"] == FAILED and item.get("why") == why("fallback")


async def check(now: datetime, scan: timedelta) -> bool:
    """True while the outage lasts. Its inputs are not signalled one by one, the end of it starts them again."""
    async with st.atomic(), st._use() as db:
        state = await st.find(*KEY) or {}
        opened = _at(state.get("opened"))
        receipts = await _recent(db, now)
        border = opened or now - SILENCE
        if any(_answered(r) and (_at(r.get("at")) or border) > border for r in receipts.values()):
            if opened is None:
                return False
            await _close(db, state["task_id"])
        elif opened:
            return True
        else:
            silent = {key: receipt for key, receipt in receipts.items() if _silent(receipt)}
            waiting = await _waiting(db, list(silent), now) if silent else 0
            if waiting:
                await _open(db, now, waiting, list(silent.values()))
            return bool(waiting)
    for item in await failed.find_failed(now, scan):
        if spent(item):
            await wake(int(item["id"]), TRIAGE)
    return False
