"""Store a private inbox handover with its evidence and coordinator notices."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.inbox.read_policy import NAMES, Row, channel
from vera_shared.inbox.routing import PRIVATE_PROJECT as PRIVATE
from vera_shared.inbox.runtime_rapid import context, gmail_copy
from vera_shared.office import chat_answer
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.office.owner_task import keep_request
from vera_shared.office.request_terms import kind_note
from vera_shared.room import task_open
from vera_shared.room.messages import add_message
from vera_shared.room.task_events import record_event

OWNER, ALARM, ALARM_REVIEW, NO_DEPARTMENT = "owner", "alarm", "alarm_review", "no_department"
NOTE = "отдел не нашёлся"
VERIFY = "verify_answer"
OWNER_REPLIED = (
    "Найден исходящий ответ владельца. Сверить его с вопросом и продолжить самим; "
    "не повторять вопрос без нового нерешённого блокера. Ответ не подтверждает завершение дела. "
    "Записать итог сверки: без действия или завершено (закрыть карточку), решает агент (продолжить работу), "
    "ждём собеседника (поставить ожидание), ждём владельца (только при новом блокере).")
_TITLES = {VERIFY: "Проверка ответа", OWNER: "Нужно решение", ALARM: "Тревога", ALARM_REVIEW: "Проверка сигнала",
           NO_DEPARTMENT: "Отдел не нашёлся"}
_STEPS = {
    VERIFY: chat_answer.REVIEW,
    OWNER: "Решить, что делать. Если без владельца нельзя, задать ему один вопрос в этой карточке.",
    ALARM: "Проверить тревогу. Владелец уже получил сообщение в Telegram. Записать, что это было.",
    ALARM_REVIEW: "Проверить исходное сообщение. Модель заметила возможную угрозу, подтверждения нет. "
                  "Владельца не уведомляли; при подтверждении реальной угрозы сообщить немедленно, "
                  "иначе закрыть как ложное срабатывание.",
    NO_DEPARTMENT: "Определить отдел. Рабочее передать отдельной карточкой с проектом, остальное решить самим. "
                   "Если проект чата знает только владелец, спросить его здесь один раз. Его ответ "
                   "«Всегда проект: название» закрепит чат, и новые сообщения оттуда придут уже с проектом.",
}


async def open_card(db: AsyncSession, row: Row, result: Row, kind: str, *, urgent: bool = False) -> str:
    """The card, its reason in the event data and the caller's receipt commit together."""
    ident, room = row["id"], office_room()
    key = f"vera-inbox-{ident}"
    project = result.get("project")
    brief = context.brief(result.get("question") or "") or context.brief(result.get("brief") or "")
    step = f"{_STEPS[kind]} [Источник](https://my.zapleo.com/#event:{ident})."
    if project and project != PRIVATE:
        step += f" Проект: {project}."
    if row.get("owner_answer"):
        step += (f" На вопрос ответил агент {by}, не владелец, ответ записан во входящем."
                 if (by := row.get("answer_agent")) else " Владелец уже ответил, ответ записан во входящем.")
    elif kind in (OWNER, NO_DEPARTMENT) and (matter := result.get("matter")):
        step += f" {kind_note(matter)}"
    step += context.remarks(row, result)
    reply = result.get("_owner_reply_event")
    if reply:
        step += f" {OWNER_REPLIED}"
    if brief and kind not in (ALARM, ALARM_REVIEW):
        step += f" Суть: {brief}"
    copies = await gmail_copy.refs(db, reply) if reply and row.get("source") == "gmail" else []
    card, created = await task_open.open_in_session(
        db, room=room, task_id=key, agent="office_dashboard",
        title=f"{_TITLES[kind]} · {NAMES[channel(row['source'])]} · №{ident}", project=PRIVATE,
        priority=1 if kind in (ALARM, ALARM_REVIEW) or urgent or result["importance"] >= 70 else 2, auto_pickup=True,
        responsible="DOT" if kind == VERIFY else SERVER_DISPATCHER, next_action=step,
        refs=[{"kind": "event", "ref": str(event)} for event in dict.fromkeys(
            [ident, *([reply, *copies] if reply else [])])])
    if created:
        await record_event(db, room=room, task_id=key, kind="metadata_updated", agent="office_dashboard",
                           source_kind="service", text=_TITLES[kind], data=facts(kind))
        await keep_request(db, room, key, ident)
        if kind == VERIFY:
            await chat_answer.note_preview(db, key, row["meta"])
    elif not any(ref.get("kind") == "event" and ref.get("ref") == str(ident) for ref in card.get("refs") or []):
        raise ValueError("inbox task id conflict")
    if not created and reply:
        await link_owner_reply(db, room, key, ident, reply, source=row.get("source"))
    if result.get("_owner_question_unavailable"):
        await escalate(db, key)
    return key


async def link_owner_reply(db: AsyncSession, room: str, key: str, ident: int, reply: int,
                           *, source: str | None = None) -> None:
    """The opener holds the task lock; preserve lifecycle and coordinator instructions."""
    task = await db.get(RoomTaskRow, (room, key), with_for_update=True)
    if task is None:
        raise ValueError("inbox task disappeared")
    present = {str(ref.get("ref")) for ref in task.refs or [] if ref.get("kind") == "event"}
    copies = await gmail_copy.refs(db, reply) if source == "gmail" else []
    missing = [event for event in [reply, *copies] if str(event) not in present]
    if not missing:
        return
    task.refs = [*(task.refs or []), *({"kind": "event", "ref": str(event)} for event in missing)]
    await record_event(
        db, room=room, task_id=key, kind="metadata_updated", agent="office_dashboard",
        source_kind="service", text=OWNER_REPLIED,
        data={"event_id": ident, "owner_reply_event": reply},
    )


def facts(kind: str) -> Row:
    """Countable marks: the same ones go to the receipt and to the card event."""
    return {"handover": kind, **({"department": NOTE} if kind == NO_DEPARTMENT else {})}


def marks(kind: str) -> Row:
    """Nothing waits for the owner any more. An alarm stays an alarm in the feed."""
    return facts(kind) if kind == ALARM else {**facts(kind), "dispatcher_reaction": "assign"}


def reason(kind: str) -> str:
    return f"{_TITLES[kind]} · передано в общую очередь Офиса"


async def escalate(db: AsyncSession, task: str) -> None:
    """Use addressed Office messages so a refused channel never waits for assignment."""
    for recipient in ("dot", "claude-duet"):
        message_id = f"owner-choice-unavailable-{task}-{recipient}"
        if await db.scalar(select(RoomMessageRow.id).where(
            RoomMessageRow.room == office_room(), RoomMessageRow.message_id == message_id,
        )):
            continue
        await add_message(
            db, room=office_room(), message_id=message_id,
            task_id=task, from_agent="office_dashboard", to_agent=recipient,
            status="request", body="Конкретный вопрос владельцу не поставлен в доставку Telegram. "
            "Возьмите приватную карточку сами, не ожидая назначения. Сначала проверьте квитанцию и ответ. "
            "Не повторяйте отправку с неизвестным исходом; недоставленный вопрос передайте разрешённым каналом.",
        )
