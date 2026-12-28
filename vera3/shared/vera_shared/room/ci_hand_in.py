"""Ожидание CI сданного PR: тот же `ci` события `waiting`, что у room_task_wait, но без держателя.

Карточка свободна и ждёт проверки. Что сделать по итогу, решает тот, кто её сдал (`hand_in` в событии)."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.mail_intake.ci_rules import refers_to
from vera_shared.room.ci_wait import OWNER, SHORT, CiCheck
from vera_shared.room.owner_block import owner_wait
from vera_shared.room.personal import is_personal
from vera_shared.room.task_events import record_event
from vera_shared.room.wait_link import wait_events
from vera_shared.timeutil import utc_naive_now

#: полный CI идёт до двадцати минут, остальное — очередь
CI_WAIT = timedelta(minutes=90)
#: master влит в ветку сдачи: её новый SHA — та же работа
CI_MERGED = "ci_merged"


@dataclass(frozen=True)
class HandIn:
    """Сдача, чей CI ждут. merging — master вливается, merged — уже влит, was_red — что падало до этого."""
    run_id: int
    project: str
    notice: str | None = None
    merging: bool = False
    merged: bool = False
    was_red: str | None = None


def wait_reason(check: CiCheck) -> str:
    return f"CI исходного PR на SHA {check.head_sha[:SHORT]}"


async def start(s: AsyncSession, row: RoomTaskRow, agent: str, check: CiCheck, hand_in: HandIn,
                action: str | None = None) -> bool:
    """Строка карточки заблокирована вызывающим. False — карточка ждёт владельца, это ожидание важнее."""
    if owner_wait(row):
        return False
    pull = f"https://github.com/{OWNER}/{check.repo}/pull/{check.pr}"
    if not is_personal(row) and not refers_to(row.refs, {pull.lower()}):
        row.refs = [*(row.refs or []), {"kind": "url", "ref": pull}]
    now = utc_naive_now()
    row.waiting_until, row.waiting_reason = now + CI_WAIT, wait_reason(check)
    row.updated_at = now
    data: dict[str, Any] = {"until_seconds": int(CI_WAIT.total_seconds()), "ci": asdict(check),
                            "hand_in": asdict(hand_in)}
    await record_event(s, room=row.room, task_id=row.task_id, kind="waiting", agent=agent, at=now,
                       fencing_token=row.fencing_token, text=row.waiting_reason,
                       data={**data, **({"action": action} if action else {})})
    return True


async def waiting(s: AsyncSession, room: str) -> list[tuple[RoomTaskRow, RoomTaskEventRow]]:
    """Свободные сданные карточки, которые ждут CI, и события их ожиданий."""
    rows = list(await s.scalars(select(RoomTaskRow).where(
        RoomTaskRow.room == room, RoomTaskRow.status == "blocked", RoomTaskRow.lease_holder.is_(None),
        RoomTaskRow.waiting_until.is_not(None)).order_by(RoomTaskRow.waiting_until)))
    events = await wait_events(s, rows)
    return [(row, event) for row in rows
            if (event := events.get(row.task_id)) and (event.data or {}).get("hand_in")]
