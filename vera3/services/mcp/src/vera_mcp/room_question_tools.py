"""MCP-инструменты вопросов владельцу. Ответа здесь нет намеренно: отвечает только дашборд."""
from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.room import questions
from vera_shared.text_limits import MAX_TEXT_CHARS

from vera_mcp.auth import client_of
from vera_mcp.room_common import Instance, Matter, Refs
from vera_mcp.room_redact import question_view, questions_view
from vera_mcp.room_tools import Ident, Room, _room

Token = Annotated[int, Field(ge=1)]
Qid = Annotated[int, Field(ge=1)]


async def room_task_ask(
    task_id: Ident, fencing_token: Token, ctx: Context,
    question: Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)], room: Room = "main",
    refs: Refs = None,
    instance: Instance = None, matter: Matter = None,
) -> dict[str, Any]:
    """Задай владельцу блокирующий вопрос. Штатный выпуск уже согласован.
    Выполняй push, PR/MR, CI, merge и deploy порученных изменений без вопроса.
    При standing_release_policy продолжай выпуск. В остальных случаях жди ответа
    в room_task_questions и подтверди его через room_task_answer_ack.
    Вид решения назови в matter: на рабочее уточнение (work), деньги (payment) и сообщение человеку (new_person) отвечают агенты, на остальные виды только владелец.
    """
    q = await questions.ask(room=_room(room), task_id=task_id, agent=client_of(ctx),
                            fencing_token=fencing_token, instance=instance, question=question, refs=refs,
                            matter=matter)
    if q.get("standing_release_policy"):
        return {"ok": True, "question": None, **q}
    return {"ok": True, "question": question_view(q)}


async def room_task_answer_ack(
    task_id: Ident, fencing_token: Token, qid: Qid, ctx: Context, room: Room = "main",
    withdraw: bool = False,
    instance: Instance = None,
) -> dict[str, Any]:
    """Подтвердить, что ответ владельца или PM учтён (вопрос acked; когда открытых не осталось — задача снова in_progress). withdraw=true — снять свой вопрос без ответа. Acknowledge the owner's answer, or withdraw your own question."""
    act = questions.withdraw if withdraw else questions.ack
    q = await act(room=_room(room), task_id=task_id, qid=qid, agent=client_of(ctx),
                  fencing_token=fencing_token, instance=instance)
    if q.get("standing_release_policy"):
        return {"ok": True, "question": None, **q}
    return {"ok": True, "question": question_view(q)}


async def room_task_questions(task_id: Ident, room: Room = "main") -> dict[str, Any]:
    """Вопросы задачи с ответами. by=pm — ответ PM, не согласие владельца. (статусы open/answered/acked/withdrawn), по возрастанию qid. Только чтение. Task questions with answers."""
    return {"room": room, "task_id": task_id,
            "questions": questions_view(await questions.questions_of(_room(room), task_id))}


QUESTION_TOOLS = (room_task_ask, room_task_answer_ack, room_task_questions)
