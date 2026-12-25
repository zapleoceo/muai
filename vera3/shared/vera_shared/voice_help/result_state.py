"""Доставка результата исполнителя срочной задачи владельцу — без миграции.

Хранилище — существующая строка `voice_command_queue`: `help_state` (VARCHAR(16), без
CHECK) несёт этап, `source` (JSONB «откуда») — квитанцию. Этапы:

    taken | opened | … ─намерение─▶ result_pending ─отправка ок─▶ closed (+квитанция)
                                          │ ─Telegram отказал─▶ result_error ─повтор─▶ …
                                          └─ исход неясен (таймаут, обрыв, упали до квитанции)
                                             ─▶ result_unknown ─сверка с чатом, один повтор─▶ …

Намерение фиксируется отдельной транзакцией ДО отправки. Точный отказ повторяется с растущей
паузой, неясный исход — один раз с пометкой (`send_policy`).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, update

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.voice_help.delivery_claim import update_source

PENDING, ERROR, UNKNOWN = "result_pending", "result_error", "result_unknown"
RESULT_WATCHED = ("taken", PENDING, ERROR)
RESULT_MAX_ERRORS = 5
#: Срок следующей попытки после точного отказа. Без него счёт отказов — от прежней версии.
RETRY_AT = "result_retry_at"


def parse_since(raw: str) -> datetime | None:
    """ISO (UTC) → naive UTC; пусто или мусор → None."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


async def executor_result(room: str, task_id: str) -> tuple[str, str, str] | None:
    """→ (агент, note, owner_result) последнего события done; None, если оба текста пусты."""
    ev = RoomTaskEventRow
    async with get_session() as s:
        row = (await s.execute(
            select(ev.agent, ev.text, ev.data).where(
                ev.room == room, ev.task_id == task_id, ev.kind == "done")
            .order_by(ev.id.desc()).limit(1))).first()
    if row is None:
        return None
    note = (row.text or "").strip()
    owner_result = str((row.data or {}).get("owner_result") or "").strip()
    return (row.agent, note, owner_result) if note or owner_result else None


@dataclass(frozen=True)
class Ending:
    """Последнее закрытие карточки: чем, кем, когда и с каким пояснением."""

    kind: str
    agent: str
    text: str
    reason: str
    at: datetime
    #: Ответ уже отправлен самим dot и привязан к квитанции (`complete_attested`).
    answered: bool = False


async def task_ending(room: str, task_id: str) -> Ending | None:
    ev = RoomTaskEventRow
    async with get_session() as s:
        row = (await s.execute(
            select(ev.kind, ev.agent, ev.text, ev.data, ev.at).where(
                ev.room == room, ev.task_id == task_id, ev.kind.in_(("done", "cancelled")))
            .order_by(ev.id.desc()).limit(1))).first()
    data = (row.data or {}) if row else {}
    return row and Ending(row.kind, row.agent or "", (row.text or "").strip(),
                          str(data.get("reason") or ""), row.at,
                          bool(data.get("receipt_id") and data.get("attestation_event_id")))


async def move(command_id: str, from_states: tuple[str, ...], to: str, now: datetime) -> bool:
    """Условный переход этапа; → True, если именно мы его сделали."""
    async with get_session() as s:
        res = await s.execute(update(VoiceCommandRow)
                              .where(VoiceCommandRow.command_id == command_id,
                                     VoiceCommandRow.help_state.in_(from_states))
                              .values(help_state=to, updated_at=now))
        return res.rowcount == 1


def result_errors(row: VoiceCommandRow) -> int:
    return int((row.source or {}).get("result_errors", 0))


async def record_error(command_id: str, errors: int, now: datetime, retry_at: datetime) -> None:
    await update_source(command_id, {"result_errors": errors, RETRY_AT: retry_at.isoformat()}, only_state=PENDING,
                        help_state=ERROR, updated_at=now)


async def record_receipt(command_id: str, message_id: int, now: datetime) -> bool:
    """Квитанция и закрытие одним UPDATE; → True, если записана именно сейчас."""
    from vera_shared.voice_help.result_delivery import store_result_receipt

    return await store_result_receipt(command_id, message_id, now)
