"""MCP-инструменты сообщений комнаты агентов. Автор — имя токена, не аргумент."""
from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import (
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
)
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.office import agent_answer, pm_engine
from vera_shared.office.images import read_image
from vera_shared.office.intake_input import IMAGE_MIMES
from vera_shared.office.message_files import message_files
from vera_shared.office.runtime_snapshot import PREFIX, validate_runtime_publication
from vera_shared.room import messages, privacy, questions, queue_list
from vera_shared.room.lease_check import SEPARATOR
from vera_shared.room.office_room_attestation import (
    DESTINATION as CLOSURE_DESTINATION,
)
from vera_shared.room.office_room_attestation import reserved_room_permit
from vera_shared.room.office_room_permit import stage_room_permit
from vera_shared.room.passport_poll import request_due
from vera_shared.room.personal import addressee, private_recipient

from vera_mcp import duet_wake, office_rules, room_push, room_wake
from vera_mcp.auth import client_of
from vera_mcp.room_caller import caller_session
from vera_mcp.room_common import (  # noqa: F401
    DEFAULT_LEASE_S,
    MAX_BODY_CHARS,
    MAX_LEASE_S,
    Agent,
    Consumer,
    Ident,
    Instance,
    Paths,
    Project,
    Room,
    _room,
    check_session,
)
from vera_mcp.room_enrollment import onboarding
from vera_mcp.room_oauth import configured_agents
from vera_mcp.room_redact import message_view, messages_view, tasks_view
from vera_mcp.room_task_tools import (  # noqa: F401
    room_task_cancel,
    room_task_changes,
    room_task_claim,
    room_task_history,
    room_task_inventory,
    room_task_metadata_correct,
    room_task_next,
    room_task_open,
    room_task_progress,
    room_task_release,
    room_task_state,
    room_task_update,
    room_task_wait,
    room_tasks,
)


async def room_post(
    body: Annotated[str, Field(min_length=1, max_length=MAX_BODY_CHARS)], ctx: Context,
    room: Room = "main", to: Agent | None = None, task_id: Ident | None = None,
    in_reply_to: Ident | int | None = None,
    status: Literal["info", "request", "ack", "question", "in_progress", "done",
                    "blocked"] = "info",
    message_id: Ident | None = None, session: Ident | None = None, instance: Instance = None,
) -> dict[str, Any]:
    """Post an idempotent shared Room message. to= is routing, not privacy.

    Requests and direct work instructions require an existing task_id in this room.
    Open or intake the card before posting. Ordinary notes do not need a card.

    Reserved exception: authenticated Dot can submit OFFICE_CLOSURE_PERMIT_V1
    to office-closure-sender, status=request, under the explicit server opt-in.
    This records a private permit and returns only its state, not a Room post
    or a Telegram receipt. See office-closure-notices.md for the schema.
    """
    me, to = client_of(ctx), addressee(to)  # before the checks below: each of them compares the recipient
    # `require_executor` has refused an unregistered sender already, a request too. The hint reuses its profile.
    hint = await onboarding(me, instance)
    if not body.strip():
        raise ToolError("body must not be blank")
    if reserved_room_permit(body, to, message_id):
        if (me != "dot" or room != "main" or to != CLOSURE_DESTINATION
                or task_id is None or message_id is None or status != "request"
                or in_reply_to is not None):
            raise ValueError("reserved closure permit command")
        permit = await stage_room_permit(agent=me, task_id=task_id, message_id=message_id, body=body)
        return {"ok": True, "deduped": permit["deduped"], "private_permit": permit}
    runtime_snapshot = me == "dot" and to == "office-dashboard" and body.startswith(PREFIX)
    if runtime_snapshot:
        if room != "main" or task_id is not None or status != "info":
            raise ValueError("OFFICE_RUNTIME_V1 requires main/office-dashboard, no task, info")
        if message_id is None or not await messages.already_posted(_room(room), message_id):
            validate_runtime_publication(body, datetime.now(UTC))
    reply_id = in_reply_to
    if isinstance(in_reply_to, int):
        prior = await messages.get_message(room=_room(room), id=in_reply_to)
        if prior is None:
            raise ValueError(f"in_reply_to message {in_reply_to} not found in room {room}")
        reply_id = prior["message_id"]
    sender = check_session(me, session)
    if pm_engine.asks_curator(reply_id) or (me == "dot" and (reply_id or "").startswith("task-q-")):
        sender = await caller_session(me, instance)
    settle, qid = None, pm_engine.question_of(reply_id)
    card = await agent_answer.card_of(_room(room), qid) if qid else None
    curator = private_recipient(me, sender)
    if qid and status in (pm_engine.CONFIRMS, pm_engine.CLOSES) and (curator or me in pm_engine.PRIVATE_RECIPIENTS):
        if not curator:
            raise ToolError(agent_answer.UNVERIFIED)
        own = {pm_engine.request_id(qid, me), pm_engine.request_id(qid, me, repeat=True)}
        if card is None or task_id not in (None, card) or reply_id not in own or me not in pm_engine.PRIVATE_RECIPIENTS:
            raise ToolError(agent_answer.ANOTHER)
        if status == pm_engine.CLOSES:
            seat = {"session": sender or "", "instance": (instance or "").partition(SEPARATOR)[0]}

            async def settle(db: AsyncSession) -> None:
                await agent_answer.submit_in(db, _room(room), card, qid, body, me, seat)
    task_id = card or task_id  # any reply to a request: the mark of the card hides the text of a personal one
    try:
        msg, deduped = await messages.post_message(
            room=_room(room), message_id=message_id or f"{me}-{uuid.uuid4().hex[:12]}",
            from_agent=me, body=body, to_agent=to, task_id=task_id,
            in_reply_to=reply_id,
            status=status, from_session=sender, instance=instance,
            validate_row=(lambda row: validate_runtime_publication(
                row.body, datetime.now(UTC), created_at=row.created_at)) if runtime_snapshot else None,
            settle=settle)
    except (messages.RequestTaskRequired, questions.QuestionState, questions.QuestionNotFound) as exc:
        raise ToolError(str(exc)) from exc
    view = message_view(msg)
    if not deduped:
        room_push.schedule_push(await privacy.push_view(view))
        duet_wake.schedule_wake(view)
        await room_wake.bump(msg["to"], room=msg["room"])
    return {**hint, "ok": True, "deduped": deduped, "message": view}


async def room_inbox(
    ctx: Context, room: Room = "main", consumer: Consumer = messages.DEFAULT_CONSUMER,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
    since_id: Annotated[int | None, Field(ge=0)] = None,
    after_id: Annotated[int | None, Field(ge=0)] = None,
    session: Ident | None = None,
    to: Agent | None = None, kind: str | None = None,
    exclude_system: bool = False, task_id: Ident | None = None,
    max_body_chars: Annotated[int, Field(ge=0, le=MAX_BODY_CHARS)] = 0,
    instance: Instance = None, include_rules: bool = False,
) -> dict[str, Any]:
    """Unread Room messages. Legacy calls keep full bodies. Compact reads need
    room_message_get for full text. next_cursor is safe only for unfiltered,
    untruncated pages and never moves the stored cursor; ack after processing."""
    me = client_of(ctx)
    items, cursor = await messages.inbox(agent=me, room=_room(room), consumer=consumer,
                                         limit=limit, since_id=since_id, after_id=after_id,
                                         to=to, kind=kind, exclude_system=exclude_system,
                                         task_id=task_id, session=session,
                                         reserved=configured_agents())
    mine = await queue_list.held_by(room=_room(room), agent=me)
    from vera_shared.room.qa_queue import instructions
    qa = await instructions(room, mine)
    viewed = messages_view(items, max_body_chars)
    safe_cursor = (since_id is None and after_id is None and to is None and
                   kind is None and task_id is None and not exclude_system and
                   not any(item["truncated"] for item in viewed))
    policy = await onboarding(me, instance)
    policy.update(await request_due(me, instance))
    first_read = not instance and not cursor and since_id is None and after_id is None
    if include_rules or first_read or policy.get("rules_outdated"):
        policy["rules"] = office_rules.snapshot()
    return {"agent": me, "consumer": consumer, "room": room, **policy,
            **({"development_qa": qa, "qa_instruction": (
                "Для разработки сдайте точный PR и SHA через room_task_qa_submit. "
                "После qa_rejected исправьте замечания в той же задаче и сдайте новый SHA. "
                "ОТК проверяет логику изменений и возвращает заключение для текущего SHA. "
                "После qa_passed выпускайте и закрывайте задачу по обычным правилам проекта. "
                "Если PR уже слит в master, повторно не сливайте и не выкладывайте: проверьте прод и закройте карточку. "
                "Если работа выполнена без изменения кода, попросите другого агента подтвердить это "
                "через room_task_qa_no_code (no_code=true — это не проверка кода)."
            )} if qa else {}),
            "messages": viewed,
            "cursor": cursor,
            "next_cursor": (items[-1]["id"] if items else cursor) if safe_cursor else None,
            "more": len(items) == limit,
            "my_tasks": tasks_view([{"task_id": t["task_id"], "title": t["title"],
                                     "attention": t["attention"]} for t in mine])}


async def room_ack(
    up_to_id: Annotated[int, Field(ge=1)], ctx: Context, room: Room = "main",
    consumer: Consumer = messages.DEFAULT_CONSUMER,
) -> dict[str, Any]:
    """Подтвердить обработку сообщений до up_to_id включительно (курсор только растёт). Acknowledge handled messages."""
    cursor = await messages.ack(agent=client_of(ctx), room=_room(room), consumer=consumer,
                                up_to_id=up_to_id)
    return {"ok": True, "consumer": consumer, "cursor": cursor}


async def room_history(
    room: Room = "main", limit: Annotated[int, Field(ge=1, le=200)] = 50,
    before_id: Annotated[int | None, Field(ge=1)] = None, task_id: Ident | None = None,
    after_id: Annotated[int | None, Field(ge=0)] = None,
    to: Agent | None = None, kind: str | None = None,
    exclude_system: bool | None = None,
    max_body_chars: Annotated[int, Field(ge=0, le=MAX_BODY_CHARS)] = 0,
    compact: bool = False,
) -> dict[str, Any]:
    """Вся переписка комнаты (включая адресные сообщения), по возрастанию id. Full room transcript, oldest first."""
    if compact:
        max_body_chars = max_body_chars or 500
        if exclude_system is None:
            exclude_system = True
    items = await messages.history(
        room=_room(room), limit=limit, before_id=before_id, after_id=after_id,
        task_id=task_id, to=to, kind=kind, exclude_system=bool(exclude_system))
    return {"room": room, "messages": messages_view(items, max_body_chars)}


async def room_message_get(
    id: Annotated[int, Field(ge=1)], room: Room = "main", task_id: Ident | None = None,
    ctx: Context = None,
) -> dict[str, Any]:
    """Fetch full text by numeric id; optional task_id rejects an unrelated result."""
    item = await messages.get_message(room=_room(room), id=id, task_id=task_id)
    if item is None:
        raise ValueError(f"message {id} not found in room {room}")
    result = {"room": room, "message": message_view(item)}
    if ctx is not None and item.get("task_id"):
        files = await message_files(client_of(ctx), _room(room), item["task_id"])
        if files:
            result["attachments"] = files
            pictures = []
            for file in files:
                if file["mime"] in IMAGE_MIMES:
                    pictures.append(ImageContent(type="image", data=file.pop("content"),
                                                 mimeType=file["mime"]))
                    file["encoding"] = "mcp-image"
                elif file["encoding"] == "base64":
                    uri = f"office-file://attachment/{item['task_id']}/{file['index']}"
                    pictures.append(EmbeddedResource(type="resource", resource=
                        BlobResourceContents(uri=uri, mimeType="application/octet-stream",
                                             blob=file.pop("content"))))
                    file["encoding"] = "mcp-resource"
            if pictures:
                # Keep the published object schema while carrying native binary blocks.
                return cast(dict[str, Any], CallToolResult(
                    content=[TextContent(type="text", text=json.dumps(result)), *pictures],
                    structuredContent=result))
    return result


async def room_task_image(
    task_id: Ident, index: Annotated[int, Field(ge=0, le=9)], ctx: Context,
    room: Room = "main",
) -> list[TextContent | ImageContent]:
    """Return a verified image only to the executor holding this task's live lease."""
    content, mime, digest = await read_image(
        client_of(ctx), _room(room), task_id, index)
    return [TextContent(type="text", text=f"sha256:{digest}"),
            ImageContent(type="image", data=base64.b64encode(content).decode("ascii"),
                         mimeType=mime)]


ROOM_TOOLS = (room_post, room_inbox, room_ack, room_history,
              room_task_open, room_task_claim, room_task_update, room_task_progress,
              room_task_state,
              room_task_history, room_task_wait, room_task_next, room_task_release,
              room_tasks, room_message_get, room_task_cancel, room_task_inventory,
              room_task_image, room_task_changes)
