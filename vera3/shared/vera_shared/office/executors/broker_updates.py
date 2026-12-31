"""Запись исполнителя под арендой прогона. Адрес карточки и полномочия берём только у Офиса."""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.redact_view import redact_view
from vera_shared.room import estimate, task_progress, task_update
from vera_shared.room.office_report import owner_result_text
from vera_shared.room.personal import is_personal
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import held_row
from vera_shared.room.task_steps import validate_steps
from vera_shared.voice_help.attest_state import attestation_for

if TYPE_CHECKING:
    from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder

log = logging.getLogger(__name__)
#: оценка своей работы: остаток в часах и причина его роста
_ESTIMATE = {"remaining_hours", "estimate_reason"}
_FIELDS = {"progress", "steps", "step_done", "result", "submit"} | _ESTIMATE
_PREFIX = "OFFICE "
_MAX_MESSAGE = 4000
GREW = "Исполнитель уточнил остаток по ходу работы."


def _text(value: Any) -> str:
    if not isinstance(value, str) or not 0 < len(value.strip()) <= 2000:
        raise ValueError("invalid Office update text")
    return redact_view(value.strip())


def _clean(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw or raw.keys() - _FIELDS:
        raise ValueError("invalid Office update")
    data = dict(raw)
    if "submit" in data and data["submit"] not in ("next", "review", "done"):
        raise ValueError("invalid submission")
    if "progress" in data:
        data["progress"] = _text(data["progress"])
    if "result" in data:
        data["result"] = _text(data["result"])
    if "steps" in data:
        steps = validate_steps(data["steps"])
        if len(steps) > 100 or any("ref" in item for item in steps):
            raise ValueError("invalid Office plan")
        data["steps"] = [{**item, "text": _text(item["text"])} for item in steps]
    if "step_done" in data and (type(data["step_done"]) is not int or not 1 <= data["step_done"] <= 100):
        raise ValueError("invalid step number")
    if "remaining_hours" in data:
        hours = data["remaining_hours"]
        if type(hours) not in (int, float) or not 0 < hours <= estimate.MAX_HOURS:
            raise ValueError("invalid estimate")
        data["remaining_hours"] = float(hours)
    if "estimate_reason" in data:
        if "remaining_hours" not in data:
            raise ValueError("estimate reason without an estimate")
        data["estimate_reason"] = _text(data["estimate_reason"])
    return data


@dataclass
class CardUpdates:
    pending: dict[int, dict[str, Any]] = field(default_factory=dict)
    submit: str | None = None
    result: str | None = None
    reported: bool = False
    last_estimate: dict[str, Any] | None = None  # последняя принятая строка только с оценкой

    def receive(self, seq: int, payload: dict[str, Any]) -> None:
        try:
            data = _clean(payload.get("update"))
        except ValueError:
            log.warning("invalid office.update at seq %s", seq)
            return
        if data.keys() <= _ESTIMATE:
            if data == self.last_estimate:
                return  # та же строка пришла и сообщением модели, и событием Брокера
            self.last_estimate = data
        self.pending[seq] = data

    def said(self, seq: int, text: Any) -> None:
        """Сообщение модели только с оценкой: Брокер без этих полей такое событие не передаёт."""
        if not isinstance(text, str) or len(text) > _MAX_MESSAGE:
            return
        line = text.strip()
        if not line.startswith(_PREFIX):
            return
        try:
            raw = json.loads(line[len(_PREFIX):])
        except (ValueError, RecursionError):
            return
        if isinstance(raw, dict) and "remaining_hours" in raw and not raw.keys() - _ESTIMATE:
            self.receive(seq, {"update": raw})

    def accepted(self, data: dict[str, Any]) -> None:
        # одна оценка не заменяет автоматический отчёт о ходе прогона
        self.reported = self.reported or bool(data.keys() - _ESTIMATE)
        self.submit = data.get("submit", self.submit)
        self.result = data.get("result", self.result)

    def owner_result(self) -> str | None:
        try:
            return owner_result_text(self.result) if self.result else None
        except ValueError:
            return None


async def _write(s: AsyncSession, row: RoomTaskRow, receipt: str, data: dict[str, Any]) -> None:
    # Захват строки held_row сериализует повторы при восстановлении. Квитанция и изменения неделимы.
    if await s.scalar(select(Event.id).where(
            Event.room == row.room, Event.task_id == row.task_id,
            Event.data["broker_update"].as_string() == receipt).limit(1)):
        return
    if "steps" in data or "step_done" in data:
        await task_update.update_held(s, row, steps=data.get("steps"), step_done=data.get("step_done"))
    hours, reason = data.get("remaining_hours"), data.get("estimate_reason")
    if hours is not None and reason is None and row.estimate_hours is not None and hours > row.estimate_hours:
        reason = GREW  # строка без причины не должна терять оценку вместе с планом и отчётом
    if progress := data.get("progress"):
        await task_progress.progress_held(s, row, result=progress, remaining_hours=hours, estimate_reason=reason)
    elif hours is not None:
        await task_progress.estimate_held(s, row, remaining_hours=hours, estimate_reason=reason)
    await record_event(s, room=row.room, task_id=row.task_id, kind="metadata_updated",
                       agent=row.lease_holder, fencing_token=row.fencing_token, data={"broker_update": receipt})


async def apply_updates(who: LeaseHolder, run: ActiveRun) -> None:
    updates = run.updates
    if not updates.pending or run.stale or run.mismatch or run.unreadable or not run.run_id:
        return
    for seq, data in sorted(updates.pending.items()):
        try:
            async with get_session() as s:
                row = await held_row(s, run.room, run.task_id, who.principal, run.fencing, who.instance)
                if is_personal(row) or await attestation_for(s, run.room, run.task_id):
                    updates.pending.clear()
                    return
                await _write(s, row, f"{run.run_id}:{seq}", data)
        except ValueError:
            log.warning("office.update rejected for run %s seq %s", run.run_id, seq)
        else:
            updates.accepted(data)
        del updates.pending[seq]
