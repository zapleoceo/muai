"""Завести срочную задачу в комнате и сообщить о ней — идемпотентно по command_id.

Дедуп — только через `task_id` (`help-<command_id>`) и `message_id` поста:
`open_task` возвращает существующую задачу как есть, `post_message` того же
id с тем же телом — дубль. Повтор слушателя, ретрай бота, перезапуск —
одна задача и один пост. Поэтому тело поста детерминировано: без времени.

Неподтверждённый источник (не `policy.source_trusted`) — та же задача, но с
пометкой в заголовке, первой строкой-предупреждением и ref `source_uncertain`:
это непроверенное входящее, а не поручение владельца. Плюс вопрос владельцу
«Это ты сказал?» (`voice_help.hold`): пока он открыт, `room_task_next` задачу
не отдаёт; ответ владельца снимает удержание.

Поручение про dot/ChatGPT (`policy.routes_to_dot`) — получатель результата
dot: ref `result_recipient: dot` и строка в next_action; ответственный тот же.

В комнату текст уходит только через `redact_secrets`.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from vera_shared.redact import redact_secrets
from vera_shared.room.messages import post_message
from vera_shared.room.tasks import open_task
from vera_shared.voice_help.fact_route import fresh_facts_action
from vera_shared.voice_help.hold import ask_owner_once
from vera_shared.voice_help.policy import (
    AGENT,
    CONFIRM_BELOW,
    DEFAULT_QUESTION,
    DOT_RESULT_NOTE,
    ESCALATE_TO,
    RESPONSIBLE,
    RESULT_RECIPIENT_REF,
    SAFETY_NOTE,
    UNCERTAIN_HOLD,
    UNCERTAIN_NOTE,
    UNCERTAIN_TITLE,
    help_room,
    help_task_id,
    in_work_window,
    project_for,
    routes_to_dot,
)

TITLE_CHARS = 80
#: Вместо слов просьбы, сказанной при окне IT STEP: заголовок и вопрос видны в Telegram.
NEUTRAL_TITLE = "Голосовая просьба"
ACTION_CHARS = 1500
DOUBT_CHARS = 40
#: Предел next_action в комнате (`task_fields`); режется хвост — «Услышано».
NEXT_ACTION_CHARS = 2000


def source_ref(source: dict[str, Any] | None) -> str:
    src = source or {}
    # session_id приходит от клиента — в комнату и он только через вычистку.
    return redact_secrets(
        f"{src.get('session_id') or '?'}@{src.get('start')}-{src.get('end')}")


def listed_doubts(source: dict[str, Any] | None) -> str:
    # Сомнения тоже от клиента: обрезаем и вычищаем, как любой его текст.
    doubts = [str(d)[:DOUBT_CHARS] for d in (source or {}).get("doubts") or []]
    return redact_secrets(", ".join(doubts) or "низкая уверенность")


REMIND_ONLY = "Только напомнить владельцу, само дело не выполнять."


def _route(clean: str) -> str:
    return f"\n{DOT_RESULT_NOTE}" if routes_to_dot(clean) else ""


def _confidence_note(confidence: float | None) -> str:
    """Исполнителю: голос признан, но хуже обычного. Без строки он бы об этом не узнал."""
    if confidence is None or confidence >= CONFIRM_BELOW:
        return ""
    return f"\nУверенность, что это голос владельца: {confidence:.2f} (обычно от {CONFIRM_BELOW})."


def _reminder_note(clean: str, confidence: float | None) -> str:
    """Напоминание прошло без вопроса как безобидное: само дело («оплатить») владелец не поручал."""
    low = confidence is not None and confidence < CONFIRM_BELOW
    return f"\n{REMIND_ONLY}" if low and "напомни" in clean.casefold() else ""


def normal_action(clean: str, *, reference_at: datetime | None = None, confidence: float | None = None) -> str:
    """next_action без удержания: при открытии и когда владелец подтвердил источник."""
    suffix = (f"\n\n{SAFETY_NOTE}{_confidence_note(confidence)}{_reminder_note(clean, confidence)}"
              f"{_route(clean)}{fresh_facts_action(clean, reference_at)}")
    budget = min(ACTION_CHARS, NEXT_ACTION_CHARS - len(suffix))
    pointer = "Read the complete original request in this task's opening Room message before acting. Preview:\n"
    if len(clean) <= budget:
        pointer = ""
    return f"{pointer}{clean[:max(0, budget - len(pointer))]}{suffix}"



def help_texts(clean: str, *, uncertain: bool, doubts: str,
               reference_at: datetime | None = None, confidence: float | None = None) -> tuple[str, str, str]:
    """→ (заголовок, next_action, тело поста). Без времени: повтор — тот же текст."""
    if not uncertain:
        action = normal_action(clean, reference_at=reference_at, confidence=confidence)
        return (f"Срочно: {clean[:TITLE_CHARS]}", action,
                f"Срочная просьба владельца голосом: {action}")
    action = (f"{UNCERTAIN_NOTE}\n{UNCERTAIN_HOLD}\n{SAFETY_NOTE}{_confidence_note(confidence)}{_route(clean)}\n"
              f"Сомнения слушателя: {doubts}\n\nУслышано: {clean[:ACTION_CHARS]}"
              )[:NEXT_ACTION_CHARS]
    return f"{UNCERTAIN_TITLE} {clean[:TITLE_CHARS]}", action, action


async def open_help_task(*, command_id: str, event_id: int | None, instruction: str,
                         source: dict[str, Any] | None, uncertain: bool = False,
                         reference_at: datetime | None = None,
                         preliminary: str = "", question: str = "",
                         confidence: float | None = None) -> str:
    """→ task_id. Повторный вызов ничего не создаёт и не публикует второй раз.

    `preliminary` — `preliminary.preliminary_note`: что владелец уже получил от Веры
    и как исполнителю подтвердить или дополнить (только подтверждённый источник).
    `question` — чего не хватает в поручении: задача ждёт ответа владельца
    (`hold.take_details`). Неподтверждённому источнику вопрос только один — об авторстве."""
    room, task_id = help_room(), help_task_id(command_id)
    clean = redact_secrets(instruction)
    src = source or {}
    doubts = listed_doubts(src)
    refs = [{"kind": "voice_command", "ref": command_id},
            {"kind": "source", "ref": source_ref(src)[:500]}]
    if uncertain:
        refs.append({"kind": "source", "ref": f"source_uncertain: {doubts}"[:500]})
    if routes_to_dot(clean):
        refs.append({"kind": "source", "ref": RESULT_RECIPIENT_REF})
    if event_id is not None:
        refs.insert(0, {"kind": "voice_event", "ref": str(event_id)})
    title, action, body = help_texts(clean, uncertain=uncertain, doubts=doubts,
                                    reference_at=reference_at, confidence=confidence)
    if in_work_window(src):
        title = f"{UNCERTAIN_TITLE} {NEUTRAL_TITLE}" if uncertain else NEUTRAL_TITLE
        question = question and DEFAULT_QUESTION
    if preliminary and not uncertain:
        note = redact_secrets(preliminary)
        action = f"{action[:max(0, NEXT_ACTION_CHARS - len(note) - 2)]}\n\n{note}"
        body += f"\n\n{note}"
    if clean not in body:
        pointer = "\nRead the complete original request in this task's opening Room message before acting."
        if "Read the complete original request" not in action:
            action = action[:NEXT_ACTION_CHARS - len(pointer)] + pointer
        body += f"\n\nComplete original request:\n{clean}"
    if uncertain:
        body += fresh_facts_action(clean, reference_at)
    await open_task(
        room=room, task_id=task_id, agent=AGENT, title=title, paths=None,
        project=project_for(src.get("app"), src.get("window_title")),
        priority=0, auto_pickup=not uncertain and not question, responsible=RESPONSIBLE,
        next_action=action, refs=refs)
    await post_message(room=room, message_id=task_id, from_agent=AGENT,
                       task_id=task_id, status="request", body=body)
    if uncertain:
        await ask_owner_once(room, task_id)
    elif question:
        await ask_owner_once(room, task_id, redact_secrets(question))
    return task_id


async def escalate(*, task_id: str, wait_round: int = 0) -> None:
    """Одно сообщение координатору на ожидание исполнителя.

    После пропажи взявшего ожидание новое, и `message_id` тоже свой."""
    suffix = f"-{wait_round}" if wait_round else ""
    await post_message(
        room=help_room(), message_id=f"{task_id}-escalate{suffix}", from_agent=AGENT,
        to_agent=ESCALATE_TO, task_id=task_id, status="request",
        body=("Срочную просьбу владельца никто не взял за 5 минут — "
              f"посмотри задачу {task_id} и назначь исполнителя. {SAFETY_NOTE}"))
