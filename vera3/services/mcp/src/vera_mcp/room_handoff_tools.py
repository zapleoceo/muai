"""MCP-инструменты передачи задачи: предложение, приём, отказ, отмена."""
from __future__ import annotations

import asyncio
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field, StrictFloat
from vera_shared.office.access_library import assignment_view
from vera_shared.room import handoff
from vera_shared.text_limits import MAX_TEXT_CHARS
from vera_shared.voice_help.fast_receive import receive_state
from vera_shared.voice_help.policy import VOICE_FALLBACK_TO, voice_dispatch_id

from vera_mcp.auth import client_of
from vera_mcp.room_common import Instance, check_session
from vera_mcp.room_enrollment import rules_reminder
from vera_mcp.room_redact import task_view
from vera_mcp.room_tools import MAX_LEASE_S, Agent, Ident, Room, _room

Token = Annotated[int, Field(ge=1)]


async def room_task_handoff(
    task_id: Ident, fencing_token: Token, to: Agent, ctx: Context, room: Room = "main",
    note: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    instance: Instance = None,
    estimate_hours: Annotated[StrictFloat | str | None, Field(
        description="Оценка работы агента, ч. Прогноз для выбранного агента, например 1,5. Пропустите, чтобы сохранить прежнюю.")] = None,
) -> dict[str, Any]:
    """Предложить задачу агенту to. Аренда остаётся у тебя, пока он не примет (room_task_handoff_accept); ему уйдёт сообщение в комнате. Отозвать — room_task_handoff_decline с cancel=true. Offer a task to another agent; the lease stays yours until accepted."""
    task = await handoff.offer(room=_room(room), task_id=task_id, agent=client_of(ctx),
                               fencing_token=fencing_token, instance=instance,
                               to_agent=to, note=note, estimate_hours=estimate_hours)
    return {"ok": True, "task": task_view(task)}


async def room_task_handoff_accept(
    task_id: Ident, ctx: Context, room: Room = "main",
    lease_seconds: Annotated[int, Field(ge=60, le=MAX_LEASE_S)] = handoff.DEFAULT_HANDOFF_LEASE_S,
    session: Annotated[str | None, Field(max_length=128)] = None,
    account: Annotated[str | None, Field(max_length=64)] = None,
    receive_voice_dispatch: bool = False, offer_id: Ident | None = None,
    instance: Instance = None,
) -> dict[str, Any]:
    """Accept an offered handoff. For an authenticated Dot, or Claude Duet once Vera has asked her too, on a verified help-vc event,
    receive_voice_dispatch=true (or session='voice-dispatch-fast' on older clients)
    acknowledges the actual Vera dispatch, waits up to 6 seconds
    for Vera's normal offer and accepts it. Only an accepted task with a fence authorizes work.
    Use the addressed handoff-… request message_id as offer_id. Required on repeated offers.
    With receive_voice_dispatch leave offer_id empty: Vera finds the live offer itself.
    Only waiting_for_dispatch/offer may be retried. All other non-OK states mean stop.
    """
    room, actor = _room(room), client_of(ctx)
    # Registration: `require_executor` refuses before this line, it wraps every call of this tool.
    session = check_session(actor, session)
    # Some installed clients cache the older schema; use an explicit opt-in in an
    # existing supported field. This is a mode selector, never a source of identity.
    receive_voice_dispatch = receive_voice_dispatch or session == "voice-dispatch-fast"
    if receive_voice_dispatch:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 6
        while True:
            state = await receive_state(room=room, task_id=task_id, actor=actor)
            if state == "offered":
                break
            remaining = deadline - loop.time()
            if state not in {"waiting_for_dispatch", "waiting_for_offer"} or remaining <= 0:
                return {"ok": False, "state": state}
            await asyncio.sleep(min(0.4, remaining))
    try:
        # Dispatch тоже адресован получателю: его номер берут вместо номера предложения.
        dispatch = voice_dispatch_id(task_id, fallback=actor == VOICE_FALLBACK_TO)
        if receive_voice_dispatch and offer_id in (None, dispatch):
            offer_id = await handoff.active_offer_id(room, task_id, actor)
        task = await handoff.accept(room=room, task_id=task_id, agent=actor, session=session,
                                    account=account, lease_seconds=lease_seconds, offer_id=offer_id,
                                    instance=instance)
    except handoff.HandoffError:
        if receive_voice_dispatch:
            state = await receive_state(room=room, task_id=task_id, actor=actor)
            if state in {"already_taken", "already_completed", "not_runnable"}:
                return {"ok": False, "state": state}
        raise
    return {"ok": True, "task": await assignment_view(task_view(task), actor), **rules_reminder()}


async def room_task_handoff_decline(
    task_id: Ident, ctx: Context, room: Room = "main",
    fencing_token: Annotated[int | None, Field(ge=1)] = None, cancel: bool = False,
    reason: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None, offer_id: Ident | None = None,
    instance: Instance = None,
) -> dict[str, Any]:
    """Получатель отказывается от передачи; cancel=true — отправитель отзывает своё предложение (нужен его fencing_token). Задача остаётся у отправителя. Use request message_id as offer_id when declining or cancelling repeated offers."""
    me = client_of(ctx)
    if cancel:
        if fencing_token is None:
            raise ValueError("cancel requires fencing_token")
        task = await handoff.cancel(room=_room(room), task_id=task_id, agent=me,
                                    fencing_token=fencing_token, instance=instance,
                                    reason=reason, offer_id=offer_id)
    else:
        task = await handoff.decline(room=_room(room), task_id=task_id, agent=me,
                                     reason=reason, offer_id=offer_id)
    return {"ok": True, "task": task_view(task)}


HANDOFF_TOOLS = (room_task_handoff, room_task_handoff_accept, room_task_handoff_decline)
