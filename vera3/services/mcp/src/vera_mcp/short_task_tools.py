"""Короткий набор Офиса: завести, взять, вести и закрыть карточку, спросить владельца.

Проверки держателя, fencing_token и личного остаются в прежних инструментах, эти их зовут."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from vera_shared.office.dispatch.offer_batches import KEY
from vera_shared.text_limits import MAX_TEXT_CHARS

from vera_mcp.auth import client_of
from vera_mcp.room_common import (
    DEFAULT_LEASE_S,
    MAX_LEASE_S,
    Batch,
    Ident,
    Instance,
    Matter,
    Project,
    Refs,
)
from vera_mcp.room_question_tools import (
    room_task_answer_ack,
    room_task_ask,
    room_task_questions,
)
from vera_mcp.room_task_tools import (
    room_task_cancel,
    room_task_claim,
    room_task_next,
    room_task_open,
    room_task_release,
)
from vera_mcp.short_access import short_tool
from vera_mcp.short_tools import session_of
from vera_mcp.short_views import (
    card_line,
    filled,
    short_question,
    taken_batch,
    taken_card,
)
from vera_mcp.tool_names import new_names

Lease = Annotated[int, Field(ge=60, le=MAX_LEASE_S)]
Token = Annotated[int, Field(ge=1)]
Qid = Annotated[int | None, Field(ge=1)]
START = ("Прочитай task_get. Подтверди оценку PM или укажи свою, с причиной изменения, "
         "через task_update(estimate_hours, estimate_reason).")
WITHOUT_CARD = {"accept_offer": "office_accept", "rebind": "task_claim"}


async def task_open(
    task_id: Ident, title: Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)], project: Project,
    responsible: Annotated[str, Field(min_length=1, max_length=128)],
    next_action: Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)],
    ctx: Context, instance: Instance = None,
    priority: Annotated[int | None, Field(ge=0, le=3)] = None,
    depends_on: Annotated[list[Ident] | None, Field(max_length=20)] = None, refs: Refs = None,
    waiting_reason: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
) -> dict[str, Any]:
    """Завести карточку в очередь, priority от 0 (срочно) до 3. С waiting_reason карточка ждёт и сама никому не выдаётся."""
    result = await room_task_open(
        task_id, ctx, title=title, project=project, responsible=responsible, next_action=next_action,
        priority=priority, depends_on=depends_on, refs=refs, waiting_reason=waiting_reason)
    return {"ok": True, "created": result["created"], "task": card_line(result["task"])}


async def task_next(
    ctx: Context, instance: Instance = None, project: Project | None = None,
    lease_seconds: Lease = DEFAULT_LEASE_S, additional: bool = False,
    batch: Batch = None,
) -> dict[str, Any]:
    """Взять следующую карточку из очереди или продолжить свою. additional=true берёт ещё одну для параллельной работы, batch=<сколько> берёт сразу несколько смежных: порядок и номера захвата в batch.cards, ненужную верни через task_finish со status=open."""
    result = await room_task_next(ctx, project=project, lease_seconds=lease_seconds, instance=instance,
                                  session=await session_of(client_of(ctx), instance), additional=additional,
                                  batch=batch)
    if not result["ok"]:
        return result
    offer = {key: result.get(key) for key in ("task_id", "offer_id", "offer_epoch", KEY)}
    answer = {"ok": True, **filled({"reason": new_names(result.get("reason") or ""), **offer})}
    if result["task"]:
        return {**answer, "task": taken_card(result["task"]), **taken_batch(result.get("batch")), "next": START}
    return {**answer, "task": None,
            "next": WITHOUT_CARD.get(result.get("action") or "", "inbox(wait_seconds=80)")}


async def task_claim(
    task_id: Ident, ctx: Context, instance: Instance = None, lease_seconds: Lease = DEFAULT_LEASE_S,
    takeover: bool = False,
    estimate_hours: float | str | None = None,
    estimate_reason: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
) -> dict[str, Any]:
    """Взять карточку или продлить аренду (takeover=true для своего потерянного экземпляра) и передавать fencing_token из ответа во все правки. Подтверди оценку PM через estimate_hours и укажи estimate_reason, если она изменилась."""
    result = await room_task_claim(task_id, ctx, lease_seconds=lease_seconds, instance=instance,
                                   session=await session_of(client_of(ctx), instance), takeover=takeover,
                                   estimate_hours=estimate_hours, estimate_reason=estimate_reason)
    if not result["ok"]:
        return result
    confirmed = estimate_hours is not None and not result.get("estimate_hint")
    return {"ok": True, **filled({"warning": result.get("warning"), "estimate_hint": result.get("estimate_hint")}),
            "task": taken_card(result["task"]), "next": "Прочитай task_get." if confirmed else START}


async def task_finish(
    task_id: Ident, fencing_token: Annotated[int, Field(ge=0)], ctx: Context, instance: Instance = None,
    status: Literal["done", "open", "blocked", "cancelled"] = "done",
    owner_result: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    note: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
) -> dict[str, Any]:
    """Отпустить карточку: done готово, open вернуть в очередь (сданную или уже готовую работу на доработку — с note «Возврат на доработку: …», новую карточку на то же не заводи; закрытую сервером раньше времени — с причиной в note), blocked нужна помощь, cancelled отменить с причиной в note. Для done напиши владельцу в owner_result 1–3 простых предложения, доказательства оставь в note."""
    if status == "cancelled":
        if not note:
            raise ToolError("Для отмены напиши причину в note.")
        result = await room_task_cancel(task_id, fencing_token, ctx, reason=note)
    else:
        try:
            result = await room_task_release(task_id, fencing_token, ctx, status=status, note=note,
                                             owner_result=owner_result, instance=instance)
        except ValueError as exc:  # без текста агент не узнает, что не так с owner_result
            raise ToolError(str(exc)) from exc
    return {"ok": True, "status": result["task"]["status"], **filled({"hint": result.get("hint")}),
            "next": "task_next"}


async def ask_owner(
    task_id: Ident, ctx: Context, instance: Instance = None,
    question: Annotated[str | None, Field(min_length=1, max_length=MAX_TEXT_CHARS)] = None,
    fencing_token: Token | None = None, ack_qid: Qid = None, withdraw_qid: Qid = None, refs: Refs = None,
    matter: Matter = None,
) -> dict[str, Any]:
    """Вопрос владельцу по карточке, обычно его задают DOT и Claude Duet. Без question покажет вопросы с ответами, ack_qid отмечает ответ прочитанным, withdraw_qid снимает свой вопрос, matter называет вид решения (work, payment и new_person решают агенты, остальные виды только владелец) и обязателен для удаления без возврата, доступа или секрета."""
    asked = [value for value in (question, ack_qid, withdraw_qid) if value is not None]
    if not asked:
        listed = await room_task_questions(task_id)
        return {"ok": True, "questions": [short_question(item) for item in listed["questions"]]}
    if len(asked) > 1 or fencing_token is None:
        raise ToolError("Передай fencing_token и что-то одно: question, ack_qid или withdraw_qid.")
    if question is not None:
        result = await room_task_ask(task_id, fencing_token, ctx, question=question, refs=refs,
                                     instance=instance, matter=matter)
    else:
        result = await room_task_answer_ack(task_id, fencing_token, ack_qid or withdraw_qid, ctx,
                                            withdraw=withdraw_qid is not None, instance=instance)
    if result["question"] is None:
        return {"ok": True, "question": None, "reason": result["instruction"]}
    return {"ok": True, "question": short_question(result["question"])}


WORK_TASK_TOOLS = tuple(short_tool(tool) for tool in (
    task_open, task_next, task_claim, task_finish, ask_owner))
