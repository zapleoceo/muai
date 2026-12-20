"""An owner can offer a live PM task. The recipient must still accept it in Room."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, StrictFloat
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.intake_common import office_room
from vera_shared.room import handoff
from vera_shared.room.source_kind import HUMAN, writing_as
from vera_shared.room.tasks import TaskBusy
from vera_shared.timeutil import utc_naive_now

from dashboard.console import protected
from dashboard.console.contracts import HandoffOptions
from dashboard.console.inbox.selection import PM

# Session labels alone do not establish identity. No same-principal lease transfer.
_PM = {PM: "dot", "PM_Astra_Cloud": "pm_astra_cloud"}
_RECIPIENTS = {"claude", "codex", *_PM.values()}


class OfferBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_fencing_token: int = Field(ge=1, strict=True)
    to: str
    estimate_hours: StrictFloat | str


def options(row: RoomTaskRow, now: datetime) -> HandoffOptions | None:
    if (row.room != office_room() or protected.is_protected_task(row.project, row.task_id)
            or row.status != "in_progress" or row.recovery_hold or row.pending_handoff_to
            or row.waiting_until or row.waiting_reason or row.holder_instance or row.holder_epoch
            or not row.lease_until or row.lease_until <= now or not row.lease_holder
            or _PM.get(row.holder_session or "") != row.lease_holder):
        return None
    return HandoffOptions(version=row.fencing_token,
                          recipients=sorted(_RECIPIENTS - {row.lease_holder}))


async def send(room: str, task_id: str, body: OfferBody, holder: str) -> None:
    def check(row: RoomTaskRow) -> None:
        # Check again under Room's task lock, including session changes on heartbeat.
        allowed = options(row, utc_naive_now())
        if not allowed or body.to not in allowed.recipients:
            raise TaskBusy("Передача недоступна. Обновите карточку")

    with writing_as(HUMAN):
        await handoff.offer(room=room, task_id=task_id, agent=holder, owner_check=check,
                            fencing_token=body.expected_fencing_token, to_agent=body.to,
                            estimate_hours=body.estimate_hours, note="Предложение по решению владельца")
