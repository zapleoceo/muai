"""Границы работы сессии в приложении: пометка `session_run` в журнале карточки, без текста.

Номер прогона — номер события его начала. Прогон принадлежит паре (экземпляр, карточка) и живёт,
пока карточка непрерывно у этого экземпляра. Начало без конца работой не считается."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.llm.usage_receipts import save_receipt
from vera_shared.room.task_errors import NoOpenRun, TaskBusy
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import held_row
from vera_shared.room.task_view import task_dict
from vera_shared.room.work_start import RUN, RUN_NOTE
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

RunState = Literal["start", "stop"]
# Этапы учёта карточки (dashboard card_tokens.STAGES). Выпуск там отдельным этапом не считается.
RunStage = Literal["work", "qa", "intake"]
FIELD, OPERATION, PROVIDER = RUN, "office-session", "app-session"
# Не progress: пометка не закрывает ожидание и проверку и не выдаёт себя за отчёт о работе.
KIND = RUN_NOTE
_LEFT = ("claimed", "handoff_accept", "released", "done", "cancelled", "lease_expired", "recovered")


async def _last(s: AsyncSession, row: RoomTaskRow, agent: str) -> Event | None:
    mark = Event.data[FIELD]
    return await s.scalar(select(Event).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.kind == KIND, Event.agent == agent,
        mark["state"].as_string().is_not(None),
        mark["instance"].as_string() == (row.holder_instance or ""),
    ).order_by(Event.id.desc()).limit(1))


async def _left_since(s: AsyncSession, row: RoomTaskRow, mark: Event) -> bool:
    """Карточка уходила из рук экземпляра. Новая эпоха того же экземпляра работу не прерывает."""
    holder = func.coalesce(Event.data["to_instance"].as_string(), "")
    return await s.scalar(select(Event.id).where(
        Event.room == row.room, Event.task_id == row.task_id, Event.id > mark.id,
        or_(Event.kind.in_(_LEFT), and_(Event.kind == "rebind", holder != (row.holder_instance or ""))),
    ).limit(1)) is not None


async def _moment(s: AsyncSession, row: RoomTaskRow) -> datetime:
    """Часы под блокировкой строки и не раньше последнего события карточки.

    Начало транзакции не годится: конец, отправленный до ответа на начало, ждёт блокировку и получил бы время раньше него."""
    latest = await s.scalar(select(func.max(Event.at)).where(Event.room == row.room, Event.task_id == row.task_id))
    now = utc_naive_now()
    return max(now, latest) if latest else now


async def _write(s: AsyncSession, row: RoomTaskRow, agent: str, mark: dict[str, Any]) -> Event:
    row.updated_at = at = await _moment(s, row)
    written = await record_event(
        s, room=row.room, task_id=row.task_id, kind=KIND, agent=agent, session=row.holder_session,
        account=row.holder_account, fencing_token=row.fencing_token, at=at,
        data={FIELD: {**mark, "instance": row.holder_instance or ""}})
    await s.refresh(written)
    return written


async def _save_usage(room: str, task_id: str, agent: str, began: Event, ended: Event) -> None:
    """Счётчики берутся из записи о конце: повтор запроса дописывает потерянную квитанцию, но не меняет её."""
    for part, used in enumerate(ended.data[FIELD]["usage"]):
        await save_receipt(
            OPERATION, began.id,
            {"provider": PROVIDER, "billing_type": "subscription", "model_served": used["model"],
             "tokens_in": used["input_tokens"], "tokens_out": used["output_tokens"],
             "cache_read_tokens": used.get("cache_read_tokens")},
            agent=agent, room=room, task_id=task_id, part=part,
            note={"stage": began.data[FIELD]["stage"], "calls": used["calls"], "source": used["source"]})


async def _step(s: AsyncSession, row: RoomTaskRow, agent: str, last: Event | None, state: RunState,
                stage: RunStage, usage: list[dict[str, Any]] | None) -> Event:
    if state == "start":
        if await attestation_for(s, row.room, row.task_id):
            raise TaskBusy("attested task permits only receipt completion")
        return await _write(s, row, agent, {"state": state, "stage": stage})
    if last is None:
        raise NoOpenRun(f"нет открытого начала работы по {row.task_id!r} с тех пор, как ты взял карточку. "
                        "Сначала task_update(run=start)")
    return await _write(s, row, agent, {"state": state, "run_id": last.id, "usage": usage or []})


async def report_run(*, room: str, task_id: str, agent: str, fencing_token: int, state: RunState,
                     instance: str | None = None, stage: RunStage = "work",
                     usage: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Повтор начала или конца возвращает прежнюю запись."""
    async with get_session() as s:
        row = await held_row(s, room, task_id, agent, fencing_token, instance)
        task, run = await run_held(s, row, state=state, stage=stage, usage=usage)
    await run.save_usage()
    return {"task": task, "run": run.view()}


@dataclass(frozen=True)
class MarkedRun:
    """Начало прогона и последняя отметка. Квитанции пишутся после фиксации отметки."""
    began: Event
    mark: Event
    repeated: bool

    @property
    def stopped(self) -> bool:
        return self.mark.data[FIELD]["state"] == "stop"

    def view(self) -> dict[str, Any]:
        return {"id": self.began.id, "started_at": f"{self.began.at.isoformat()}Z",
                **({"stopped_at": f"{self.mark.at.isoformat()}Z"} if self.stopped else {}),
                **({"repeated": True} if self.repeated else {})}

    async def save_usage(self) -> None:
        if self.stopped:
            await _save_usage(self.mark.room, self.mark.task_id, self.mark.agent, self.began, self.mark)


async def run_held(s: AsyncSession, row: RoomTaskRow, *, state: RunState, stage: RunStage = "work",
                   usage: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any], MarkedRun]:
    """Строку заблокировал и сверил `held_row` в этой же транзакции."""
    agent = row.lease_holder
    last = await _last(s, row, agent)
    if last is not None and await _left_since(s, row, last):
        last = None
    repeated = last is not None and last.data[FIELD]["state"] == state
    mark = last if repeated else await _step(s, row, agent, last, state, stage, usage)
    began = mark if state == "start" else await s.get_one(Event, mark.data[FIELD]["run_id"])
    await s.refresh(row)
    return task_dict(row), MarkedRun(began, mark, repeated)
