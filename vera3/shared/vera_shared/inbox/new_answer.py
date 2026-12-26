"""The owner replaced an agent's answer that already became work: a card, a brief at PM or a closed card.

The new answer always reaches somebody: the holder of the card, PM, or DOT and Duet in a new card when the first one is
closed. The owner gets no message of his own, only the reply to what he has just written (`told`).
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox.answer_intent import is_no_task_answer, no_task_reason
from vera_shared.office.answer_rule import OWNER
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.room.messages import add_message
from vera_shared.room.task_open import open_in_session
from vera_shared.room.task_status import FINAL_STATUSES

RECEIPT, BRIEF = "inbox_receipt", "office_pm"
#: The field of the question row with the words for the owner.
TOLD = "delivered"
MAX_CHARS = 2000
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
    task = await db.get(Task, (office_room(), task_id), populate_existing=True)
    if task is not None and task.status not in FINAL_STATUSES:
        # An agent never answers after the owner, so one question is replaced once. No text is copied.
        await add_message(db, room=office_room(), message_id=f"inbox-q-{event_id}-owner", from_agent=OWNER,
                          to_agent=task.lease_holder, task_id=task_id, status="info",
                          body=(f"[ответ владельца на уточнение по входящему №{event_id} заменяет ответ {agent}, "
                                f"прежний остаётся в истории] Сверь работу с новым ответом: #inbox:{event_id}"))
        return f"Ответ записан вместо ответа агента и передан в карточку {task_id}."
    if task is None and brief is not None and brief.body["state"] != "ready":
        return _to_pm(event_id, receipt, brief, text)
    return await _after_close(db, event_id, receipt, task_id, agent)


def _to_pm(event_id: int, receipt: Item, brief: Item, text: str) -> str:
    if is_no_task_answer(text) and brief.body["sources"] == [str(event_id)]:
        brief.body = {**brief.body, "state": "replaced", "engine": None, "reason": "Владелец ответил, что задача не нужна"}
        receipt.body = {**receipt.body, "decision": "memory", "task_id": None, "pm_preparing": False, "review": False,
                        "clarification": True, "reaction": "memory", "dispatcher_reaction": "no_action",
                        "reason": no_task_reason(None)}
        return "Ответ записан. Подготовка ТЗ остановлена, карточки не будет."
    said = redact_view(text)
    more = f"… Полностью: #inbox:{event_id}" if len(said) > MAX_CHARS else ""
    reason = "Готовится ТЗ PM с новым ответом владельца"
    kept = {k: v for k, v in brief.body.items() if k not in _MADE}
    # `attempts` names the event of the engine and the attempt of the queue, so the next one is a new one.
    brief.body = {**kept, "state": "queued", "attempts": brief.body["attempts"] + 1, "reason": reason,
                  "goal": (f"{brief.body['goal']}\nНовый ответ владельца по входящему №{event_id}, он заменяет прежний ответ "
                           f"агента и важнее написанного выше: {said[:MAX_CHARS]}{more}")}
    receipt.body = {**receipt.body, "pm_preparing": True, "reason": reason}
    return "Ответ записан вместо ответа агента. PM готовит ТЗ заново, уже с ним."


async def _after_close(db: AsyncSession, event_id: int, receipt: Item, closed: str, agent: str) -> str:
    """A closed card is not opened again. The key has no "vera-inbox-": that prefix means the first card of an input."""
    key = f"inbox-answer-{event_id}"
    await open_in_session(
        db, room=office_room(), task_id=key, agent="office_dashboard", title=f"Новый ответ владельца · №{event_id}",
        project="personal", priority=1, auto_pickup=True, responsible=SERVER_DISPATCHER,
        refs=[{"kind": "event", "ref": str(event_id)}],
        next_action=(f"Карточка {closed} сделана по ответу агента {agent} и закрыта, потом владелец ответил иначе. Прочитать новый "
                     f"ответ: #inbox:{event_id}. Сверить с ним сделанное, доделать или исправить. Источник: "
                     f"https://my.zapleo.com/#event:{event_id}."))
    receipt.body = {**receipt.body, "decision": "action", "task_id": key, "closed_task_id": closed, "review": False,
                    "pm_preparing": False, "reason": "Новый ответ владельца · передано DOT и Claude Duet"}
    return (f"Ответ записан, но карточка {closed} уже закрыта. DOT и Claude Duet сверят сделанное с новым ответом "
            f"в карточке {key}.")


def told(question: dict[str, object] | None) -> str | None:
    """Where the new answer went, in words for the owner. None: the ordinary way."""
    value = (question or {}).get(TOLD)
    return value if isinstance(value, str) else None
