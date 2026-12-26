"""Путь срочной просьбы в строке очереди (`voice_command_queue.help_state`).

    ready ──open──▶ opened ─5 мин─▶ escalated
                      │ ─20 мин─▶ reminded
                      └─claim─▶ taken ─исполнитель пропал─▶ opened (новое ожидание)
    любой из них ─сутки без движения─▶ stalled ─карточка сдвинулась─▶ прежний этап

Подтверждения «Это ты сказал?» больше нет (11.10.2026): задача открывается
сразу, неуверенный источник помечается в ней самой. Строки `confirm`/`asked`
от прежней версии бот открывает так же, как `ready`. Отметки «сообщили
владельцу» — колонки, а не лог: после перезапуска бот видит, что уже сказано.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, or_, select, update

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room.source_kind import SERVICE
from vera_shared.voice_help.delivery_claim import update_source
from vera_shared.voice_help.owner_notice import KEY as NOTICE
from vera_shared.voice_help.policy import AGENT, help_room
from vera_shared.voice_help.result_delivery import REPEAT_AT
from vera_shared.voice_help.result_state import ERROR, PENDING, RETRY_AT, UNKNOWN
from vera_shared.voice_help.send_policy import stamp
from vera_shared.voice_help.tracking import FINAL_TASK_STATUSES

WATCHED = ("opened", "escalated", "reminded")
#: Сутки без движения: конечный этап. Из него выводит только движение карточки: ответ владельца, работа, закрытие.
STALLED = "stalled"
#: Ключи `source`: с какого времени просьбу ведёт слежение и с какого этапа она застыла.
SEEN_AT, STALLED_FROM = "watch_seen_at", "stalled_from"
#: Номер ответа владельца, после которого карточку вернули агентам, и тот, после которого просьба застыла.
RETURNED_FOR, STALLED_FOR = "returned_for_answer", "stalled_for_answer"
#: Начало текущего ожидания исполнителя и его номер (0 — первое, с открытия).
WAIT_FROM, WAIT_ROUND = "wait_from", "wait_round"
#: `status` строки очереди, пока задачу никто не взял: не `pending` (бот взял
#: бы её снова) и не `done` — закрывает её `release_held` на claim/отмене.
HELD = "opened"


async def _set(command_id: str, now: datetime, **values: object) -> None:
    async with get_session() as s:
        await s.execute(update(VoiceCommandRow)
                        .where(VoiceCommandRow.command_id == command_id,
                               VoiceCommandRow.help_state.not_in(("closed", "cancelled", "result_pending", "result_unknown", "result_review")))
                        .values(updated_at=now, **values))


async def mark_opened(command_id: str, task_id: str, now: datetime) -> None:
    await _set(command_id, now, help_state="opened", task_id=task_id, task_opened_at=now)


async def hold_command(command_id: str, now: datetime) -> None:
    async with get_session() as s:
        await s.execute(update(VoiceCommandRow).where(
            VoiceCommandRow.command_id == command_id,
            VoiceCommandRow.status.in_(("pending", "processing", HELD)),
            VoiceCommandRow.help_state.not_in(("closed", "result_unknown", "result_review"))
        ).values(status=HELD, error=None, updated_at=now))


async def release_held(command_id: str, now: datetime) -> None:
    """Задачу взяли или закрыли — строка очереди готова (текст живёт в событии)."""
    async with get_session() as s:
        await s.execute(update(VoiceCommandRow)
                        .where(VoiceCommandRow.command_id == command_id,
                               VoiceCommandRow.status == HELD)
                        .values(status="done", instruction="", updated_at=now))


@dataclass(frozen=True)
class Watched:
    """Что нужно, чтобы решить, пора ли проверять просьбу, не читая её целиком."""

    command_id: str
    #: Изменилось — просьба или её карточка сдвинулась, проверять сразу.
    mark: tuple[object, ...]
    #: Последнее движение: строка очереди, событие не от Веры, отклик исполнителя.
    moved_at: datetime
    #: Назначенный срок повторной отправки.
    wake_at: datetime | None


async def watched_help() -> list[Watched]:
    """Кого вести дальше, одним запросом. `result_unknown` — только со сроком повтора:
    прежние молчат и дальше. `stalled` — только когда карточка после этого сдвинулась."""
    q, t, ev = VoiceCommandRow, RoomTaskRow, RoomTaskEventRow
    # Вера и служба сами продлевают и предлагают карточку: это не движение.
    last = (select(func.max(ev.id)).where(
        ev.room == help_room(), ev.task_id == q.task_id, ev.agent != AGENT,
        or_(ev.source_kind.is_(None), ev.source_kind != SERVICE)).correlate(q).scalar_subquery())
    retry, repeat = q.source[RETRY_AT].as_string(), q.source[REPEAT_AT].as_string()
    async with get_session() as s:
        rows = (await s.execute(
            select(q.command_id, q.help_state, q.updated_at, q.task_opened_at, retry.label("retry_at"),
                   repeat.label("repeat_at"), t.status, t.lease_holder, t.fencing_token,
                   t.holder_seen_at, ev.id.label("event_id"), ev.at.label("event_at"))
            .outerjoin(t, and_(t.room == help_room(), t.task_id == q.task_id))
            .outerjoin(ev, ev.id == last)
            .where(or_(q.help_state.in_(WATCHED + ("taken", PENDING, ERROR)),
                       and_(q.help_state == UNKNOWN, repeat.is_not(None)),
                       and_(q.help_state == STALLED,
                            or_(t.status.in_(FINAL_TASK_STATUSES), ev.at > q.updated_at))),
                   q.task_id.is_not(None))
            .order_by(q.created_at))).all()
    return [Watched(
        r.command_id,
        (r.help_state, r.updated_at, r.task_opened_at, r.status, r.lease_holder, r.fencing_token, r.event_id),
        max(at for at in (r.updated_at, r.event_at,
                          r.holder_seen_at if r.lease_holder != AGENT else None) if at is not None),
        stamp(r.repeat_at if r.help_state == UNKNOWN else r.retry_at if r.help_state == ERROR else None),
    ) for r in rows]


async def load_help(command_ids: list[str]) -> list[VoiceCommandRow]:
    async with get_session() as s:
        return list((await s.execute(
            select(VoiceCommandRow).where(VoiceCommandRow.command_id.in_(command_ids))
            .order_by(VoiceCommandRow.created_at))).scalars())


async def mark_seen(command_id: str, state: str, now: datetime) -> None:
    """Просьбу застали живой. Без этой отметки она застыла ещё до слежения, и о ней молчим."""
    await update_source(command_id, {SEEN_AT: now.isoformat()}, only_state=state)


async def mark_stalled(command_id: str, state: str, now: datetime, answer: int) -> bool:
    return await update_source(command_id, {STALLED_FROM: state, STALLED_FOR: answer}, only_state=state,
                               help_state=STALLED, updated_at=now)


async def mark_returned(command_id: str, state: str, now: datetime, answer: int) -> bool:
    """Карточка снова у агентов: сутки отсчитываются заново, место для слова об исходе свободно."""
    return await update_source(command_id, {RETURNED_FOR: answer, NOTICE: None}, only_state=state, updated_at=now)


async def resume_stalled(command_id: str, state: str, now: datetime) -> bool:
    """Карточка сдвинулась: вернуть этап, дальше ответ владельца и итог идут обычным путём.

    Сообщение на команду одно, поэтому место «нет движения» освобождается для слова об исходе."""
    return await update_source(command_id, {NOTICE: None}, only_state=STALLED,
                               help_state=state, updated_at=now)


async def mark_taken(command_id: str, agent: str, now: datetime) -> None:
    await _set(command_id, now, help_state="taken", taken_by=agent[:64], taken_at=now)


async def mark_holder_lost(command_id: str, now: datetime, wait_round: int) -> bool:
    """Взявший пропал: строка снова `opened`, отсчёт до повышения срочности — с `now`.

    Только из `taken`: параллельно записанный итог не затирается."""
    return await update_source(command_id, {WAIT_FROM: now.isoformat(), WAIT_ROUND: wait_round},
                               only_state="taken", help_state="opened", updated_at=now)


async def mark_escalated(command_id: str, now: datetime) -> None:
    await _set(command_id, now, help_state="escalated", escalated_at=now)


async def mark_closed(command_id: str, now: datetime) -> None:
    """Задачу закрыли, так никто и не взяв (отменил владелец) — следить нечего."""
    await _set(command_id, now, help_state="closed")
