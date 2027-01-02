"""The owner replaced an agent's answer that already became work: a card, a brief at PM or a closed card.

The new answer always reaches somebody: the holder of the card, PM, or DOT and Duet in a new card when the first one is
closed or its executor cannot open the message. The step of a live card says it too, for whoever takes the card later. The words themselves are read by `event_get`, with the rights of the
message; the Room gets only its number. The owner gets no message of his own, only the reply to what he has just written (`told`).
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.answer_intent import is_no_task_answer, no_task_reason
from vera_shared.office.answer_rule import OWNER
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.full_brief import ACTION, WRITER, card_step, whole_step
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.room.answer_check import check_id
from vera_shared.room.messages import add_message
from vera_shared.room.personal import is_personal
from vera_shared.room.privacy import holder_reads
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import MAX_DEPENDS_ON
from vera_shared.room.task_open import open_in_session
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.text_limits import MAX_TEXT_CHARS
from vera_shared.timeutil import utc_naive_now

RECEIPT, BRIEF = "inbox_receipt", "office_pm"
#: The field of the question row with the words for the owner.
TOLD = "delivered"
CONFIRMED = "Ответ совпал с ответом агента и записан как ваш. Работа идёт дальше."
MAX_CHARS = MAX_TEXT_CHARS
#: What PM made of the old answer. Without it the brief is written anew, a running attempt finds itself outdated.
_MADE = frozenset(("brief", "models", "complexity", "qa_required", "decision_reason", "executor_model", "executor_principal",
                   "broker_key", "broker_job", "broker_context", "policy", "engine", "until"))


async def lock(db: AsyncSession, event_id: int) -> tuple[Item | None, Item | None]:
    """The receipt and the brief at PM. The brief is locked first, as in `office_pm.issue`."""
    key = str(event_id)
    task_id = await db.scalar(select(Item.body["task_id"].as_string()).where(Item.kind == RECEIPT, Item.id == key))
    brief = await db.get(Item, (BRIEF, task_id), with_for_update=True, populate_existing=True) if task_id else None
    return await db.get(Item, (RECEIPT, key), with_for_update=True, populate_existing=True), brief


async def deliver(db: AsyncSession, event_id: int, receipt: Item, brief: Item | None, agent: str, text: str) -> str:
    """Hand the new answer over. Returns what to tell the owner. The caller commits it together with the answer."""
    task_id = str(receipt.body["task_id"])
    # Locked after the rows of the message, as `rapid._commit` does: the card cannot be closed before the message is written.
    task = await db.get(Task, (office_room(), task_id), with_for_update=True, populate_existing=True)
    if task is not None and task.status not in FINAL_STATUSES:
        # An agent never answers after the owner, so one question is replaced once. No text is copied.
        # A free personal card waits for the check below, and every executor of the Office reads the message.
        held = task.lease_holder is not None and task.lease_until is not None and task.lease_until > utc_naive_now()
        reads = await holder_reads(db, task, event_id) or (not held and is_personal(task))
        await add_message(db, room=office_room(), message_id=f"inbox-q-{event_id}-owner", from_agent=OWNER,
                          to_agent=task.lease_holder, task_id=task_id, status="info",
                          body=(f"[ответ владельца на уточнение по входящему №{event_id} заменяет ответ {agent}, "
                                f"прежний остаётся в истории] "
                                + (f"Прочитай его через event_get {event_id}, поле answer, и сверь работу." if reads else
                                   f"Работу сверят с ним DOT и Claude Duet: карточка {check_id(event_id)}.")))
        await _mark_step(db, task, (
            f"Ответ агента {agent} на уточнение по входящему №{event_id} заменён, решено иначе. "
            + (f"До работы прочитай новый ответ: event_get {event_id}, поле answer. Если он не открывается, спроси DOT или "
               "Claude Duet." if reads else f"С новым ответом работу сверяют DOT и Claude Duet в карточке {check_id(event_id)}.")))
        if reads:
            return f"Ответ записан вместо ответа агента и передан в карточку {task_id}."
        return await _by_curators(db, event_id, task, agent, held=held)
    if task is None and brief is not None and brief.body["state"] != "ready":
        return _to_pm(event_id, receipt, brief, text)
    return await _after_close(db, event_id, receipt, task_id, agent)


async def _mark_step(db: AsyncSession, task: Task, note: str) -> None:
    """`task_claim` shows the step and no history, so the note stands first in it. A long step keeps its whole text.

    The step is read by `pm_consent` as well. The note names no matter of the owner, else every question of the card
    would pass by the model of PM."""
    whole = f"{note}\n\n{await whole_step(db, task.room, task.task_id, task.next_action) or ''}".strip()
    task.next_action = card_step(whole)
    task.updated_at = utc_naive_now()
    if task.next_action != whole:
        await record_event(db, room=task.room, task_id=task.task_id, kind="metadata_updated", agent=WRITER,
                           source_kind="service", text=whole, data={"action": ACTION})
    await record_event(db, room=task.room, task_id=task.task_id, kind="progress", agent=WRITER, source_kind="service",
                       text=note)


def _to_pm(event_id: int, receipt: Item, brief: Item, text: str) -> str:
    if is_no_task_answer(text) and brief.body["sources"] == [str(event_id)]:
        brief.body = {**brief.body, "state": "replaced", "engine": None, "reason": "Владелец ответил, что задача не нужна"}
        receipt.body = {**receipt.body, "decision": "memory", "task_id": None, "pm_preparing": False, "review": False,
                        "clarification": True, "reaction": "memory", "dispatcher_reaction": "no_action",
                        "reason": no_task_reason(None)}
        return "Ответ записан. Подготовка ТЗ остановлена, карточки не будет."
    said = redact_view(text)
    more = f"… Полностью: event_get {event_id}, поле answer" if len(said) > MAX_CHARS else ""
    reason = "Готовится ТЗ PM с новым ответом владельца"
    kept = {k: v for k, v in brief.body.items() if k not in _MADE}
    # `attempts` names the event of the engine and the attempt of the queue, so the next one is a new one.
    brief.body = {**kept, "state": "queued", "attempts": brief.body["attempts"] + 1, "reason": reason,
                  "goal": (f"{brief.body['goal']}\nНовый ответ владельца по входящему №{event_id}, он заменяет прежний ответ "
                           f"агента и важнее написанного выше: {said[:MAX_CHARS]}{more}")}
    receipt.body = {**receipt.body, "pm_preparing": True, "reason": reason}
    return "Ответ записан вместо ответа агента. PM готовит ТЗ заново, уже с ним."


async def _open(db: AsyncSession, event_id: int, step: str) -> str:
    """A card for DOT and Duet. It is personal, so others neither see nor take it."""
    await open_in_session(
        db, room=office_room(), task_id=check_id(event_id), agent="office_dashboard", title=f"Новый ответ владельца · №{event_id}",
        project="personal", priority=1, auto_pickup=True, responsible=SERVER_DISPATCHER,
        refs=[{"kind": "event", "ref": str(event_id)}],
        next_action=(f"{step} Новый ответ: event_get {event_id}, поле answer. Его текст в общие карточки и сообщения не "
                     f"копировать. Источник: https://my.zapleo.com/#event:{event_id}."))
    return check_id(event_id)


async def _by_curators(db: AsyncSession, event_id: int, task: Task, agent: str, *, held: bool) -> str:
    """The executor cannot open the message: a run of the broker, or a card that is not made from this message.

    A free card waits for the check, else anybody may start it by the old answer. Work in progress is not stopped."""
    work = task.task_id
    key = await _open(db, event_id, (
        f"Карточка {work} идёт по ответу агента {agent}, потом владелец ответил иначе. "
        + (f"Её исполнитель {task.lease_holder} это входящее прочитать не может: сверить его работу с новым ответом, "
           "поправить задание карточки или вернуть её на доработку." if held else
           "Она ждёт этой сверки: поправить её задание или отменить её, потом завершить эту карточку как готовую (done), "
           "тогда та снова пойдёт в работу.")))
    if not held and key not in task.depends_on and len(task.depends_on) < MAX_DEPENDS_ON:
        task.depends_on = [*task.depends_on, key]
        await record_event(db, room=task.room, task_id=work, kind="metadata_updated", agent="office_dashboard",
                           data={"depends_on": task.depends_on}, text="Ждёт сверки с новым ответом владельца")
    return f"Ответ записан вместо ответа агента. DOT и Claude Duet сверят с ним карточку {work}, их карточка {key}."


async def _after_close(db: AsyncSession, event_id: int, receipt: Item, closed: str, agent: str) -> str:
    """A closed card is not opened again."""
    key = await _open(db, event_id, f"Карточка {closed} сделана по ответу агента {agent} и закрыта, потом владелец ответил "
                                    "иначе. Сверить сделанное с новым ответом, доделать или исправить.")
    receipt.body = {**receipt.body, "decision": "action", "task_id": key, "closed_task_id": closed, "review": False,
                    "pm_preparing": False, "reason": "Новый ответ владельца · передано в общую очередь Офиса"}
    return (f"Ответ записан, но карточка {closed} уже закрыта. DOT и Claude Duet сверят сделанное с новым ответом "
            f"в карточке {key}.")


def told(question: dict[str, object] | None) -> str | None:
    """Where the new answer went, in words for the owner. None: the ordinary way."""
    value = (question or {}).get(TOLD)
    return value if isinstance(value, str) else None
