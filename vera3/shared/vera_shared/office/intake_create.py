"""Office intake: создание задачи (идемпотентно по client_task_id) и достройка
задачи с картинками после загрузки вложений."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.office import images
from vera_shared.office import repository as repo
from vera_shared.office.acl import (
    DASHBOARD_UPLOAD_PRINCIPAL,
    DASHBOARD_UPLOAD_RECEIVER,
    OfficePrincipal,
    authorize,
)
from vera_shared.office.full_brief import NEXT_ACTION_MAX
from vera_shared.office.intake_common import (
    TASK_PREFIX,
    IntakeBusy,
    IntakeConflict,
    IntakeNotFound,
    office_room,
)
from vera_shared.office.intake_input import (
    MAX_BODY,
    MAX_TITLE,
    ORIGIN_KEYS,
    RECIPIENT_KEYS,
    clean_attachments,
    clean_context,
    clean_ids,
    clean_map,
    clean_text,
    payload_hash,
)
from vera_shared.office.owner_task import keep_request
from vera_shared.redact import redact_secrets
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.messages import MessageConflict, add_message
from vera_shared.room.task_open import open_in_session
from vera_shared.voice_help.attest_state import attestation_for

BODY_ACTION_CHARS = 1500
#: status ответа приёма, когда вход относится к IT STEP и карточка не заводится
JIRA_ONLY_STATUS = "jira_only"


async def _replay(principal: OfficePrincipal, client_task_id: str, digest: str, title: str,
                  body: str, files: list[dict[str, Any]], **routing: Any) -> dict[str, Any]:
    """Повтор client_task_id: та же карточка. Чужое содержимое — payload_mismatch."""
    has_images = bool(images.expected_images(files))
    async with get_session() as s:
        row = await repo.origin_by_client(s, principal.name, client_task_id)
        if row is None:
            raise IntakeBusy("client_task_id is being created, retry")
        if row.payload_hash != digest:
            raise IntakeConflict("payload_mismatch",
                                 "client_task_id already used with a different payload")
        room, task_id = row.room, row.task_id
        task = await s.get(RoomTaskRow, (room, task_id))
        if task is not None:
            status = task.status
        elif has_images:
            status = "pending_media"
        else:  # источник без карточки остался от прежнего приёма: достраиваем
            status = await _open_room_task(s, principal, room, task_id, title, body,
                                           client_task_id, **routing)
        revision = await repo.revision_of(s, room, task_id)
    if status == "pending_media" and await complete_image_task(principal, room, task_id, files):
        status = "open"
    return {"task_id": task_id, "client_task_id": client_task_id, "status": status,
            "created": False, "revision": revision}


async def _post_request(s: AsyncSession, principal: OfficePrincipal, room: str, task_id: str,
                        body: str, to_agent: str | None) -> None:
    """Просьба пишется один раз: строка карточки уже под блокировкой этой транзакции."""
    if await attestation_for(s, room, task_id):
        raise MessageConflict("attested task cannot receive an intake request")
    prior = (await s.execute(select(RoomMessageRow).where(
        RoomMessageRow.room == room, RoomMessageRow.message_id == task_id))).scalar_one_or_none()
    if prior is None:
        await add_message(s, room=room, message_id=task_id, from_agent=principal.name,
                          to_agent=to_agent, task_id=task_id, status="request", body=body)
    elif (prior.from_agent, prior.body) != (principal.name, body):
        raise MessageConflict(f"message_id {task_id!r} already used with a different payload")


async def _open_room_task(s: AsyncSession, principal: OfficePrincipal, room: str, task_id: str,
                          title: str, body: str, client_task_id: str,
                          image_indexes: list[int] | None = None, *,
                          priority: int | None = None, assignee: str | None = None,
                          suggested: str | None = None,
                          refs: list[dict[str, str]] | None = None, event_id: int | None = None) -> str:
    """Карточка и просьба в транзакции вызывающего → статус карточки. Origin сюда не передаётся."""
    from vera_shared.office.task_intake import route_for  # цикл: task_intake зовёт create_task

    clean = redact_secrets(body)
    dashboard_upload = principal == DASHBOARD_UPLOAD_PRINCIPAL
    note = ""
    if image_indexes:
        note = ("Verified attachments: claim task, then read this Room message with "
                "room_message_get for bytes and SHA-256; image clients may also use "
                "room_task_image, indexes " + ", ".join(map(str, image_indexes)) + ".")
    route = route_for(assignee)
    pickup = not dashboard_upload and route.auto_pickup
    receiver = DASHBOARD_UPLOAD_RECEIVER if dashboard_upload else assignee or suggested or route.responsible
    manual = ("Ожидается приём вложения адресатом" if dashboard_upload
              else route.waiting_reason)
    card, created = await open_in_session(
        s, room=room, task_id=task_id, agent=principal.name, title=title[:MAX_TITLE],
        project=principal.project, priority=priority, auto_pickup=pickup, responsible=receiver,
        waiting_reason=None if pickup else manual, require_assignment=True,
        next_action=(f"{clean[:BODY_ACTION_CHARS]}\n\n{note}" if note
                     else clean[:NEXT_ACTION_MAX]),
        refs=[{"kind": "source", "ref": f"office:{principal.name}:{client_task_id}"},
              *(refs or [])])
    if created and event_id is not None:
        await keep_request(s, room, task_id, event_id)
    if not (assignee or suggested):  # адресную просьбу отправляет вызывающий (request_pickup)
        await _post_request(s, principal, room, task_id, f"{clean}\n\n{note}" if note else clean,
                            DASHBOARD_UPLOAD_RECEIVER if dashboard_upload else None)
    return str(card["status"])


async def complete_image_task(principal: OfficePrincipal, room: str, task_id: str,
                              attachments: list[dict[str, Any]]) -> bool:
    if not await images.all_images_stored(room, task_id, attachments):
        return False
    async with get_session() as s:
        origin = await repo.origin_of(s, task_id)
        if (origin is None or origin.creator_principal != principal.name
                or origin.creator_project != principal.project or origin.room != room):
            raise IntakeNotFound("task not found")
        if origin.pending_title is None or origin.pending_body is None:
            raise IntakeConflict("payload_mismatch", "image task has no pending content")
        await _open_room_task(s, principal, room, task_id, origin.pending_title,
                              origin.pending_body, origin.client_task_id,
                              list(images.expected_images(attachments)))
    return True


async def create_task(principal: OfficePrincipal, client_task_id: str, title: str, body: str,
                      origin: dict[str, Any], result_recipient: dict[str, Any],
                      causation_id: str | None = None, context: dict[str, Any] | None = None,
                      attachments: list[dict[str, Any]] | None = None, *,
                      task_id: str | None = None, priority: int | None = None,
                      assignee: str | None = None,
                      suggested: str | None = None,
                      refs: list[dict[str, str]] | None = None,
                      event_id: int | None = None) -> dict[str, Any]:
    """Не вызывать из каналов напрямую: вход — `task_intake.submit`.

    created=True — новая задача; повтор с тем же содержимым — существующая; иное — конфликт."""
    authorize(principal, "create")
    clean_ids(client_task_id, causation_id)
    title, body = clean_text(title, "title", MAX_TITLE), clean_text(body, "body", MAX_BODY)
    origin = clean_map(origin, "origin", ORIGIN_KEYS)
    recipient = clean_map(result_recipient, "result_recipient", RECIPIENT_KEYS)
    ctx, files = clean_context(context), clean_attachments(attachments)
    digest = payload_hash(title, body, origin, recipient, ctx, files)
    room = office_room()
    if is_jira_only(principal.project, task_id):
        # IT STEP ведётся только в Jira: вход принят и обработан, карточки и origin нет.
        return {"task_id": None, "client_task_id": client_task_id, "status": JIRA_ONLY_STATUS,
                "revision": 0, "created": False}
    has_images = bool(images.expected_images(files))
    routing: dict[str, Any] = {"priority": priority, "assignee": assignee,
                               "suggested": suggested, "refs": refs, "event_id": event_id}
    task_id = task_id or f"{TASK_PREFIX}{uuid.uuid4()}"
    # Источник, карточка и просьба — одна транзакция: сбой не оставляет ничего.
    async with get_session() as s:
        known = await repo.origin_by_client(s, principal.name, client_task_id) is not None
        if not known:
            try:
                await repo.insert_origin(
                    s, room=room, task_id=task_id, creator_principal=principal.name,
                    creator_project=principal.project,
                    client_task_id=client_task_id, payload_hash=digest, origin=origin,
                    result_recipient=recipient, context=ctx, attachments=files,
                    pending_title=title if has_images else None,
                    pending_body=body if has_images else None,
                    correlation_id=f"{room}/{task_id}",
                    causation_id=causation_id)
            except IntegrityError:  # параллельный создатель успел раньше
                await s.rollback()
                known = True
        if not known:
            status = "pending_media" if has_images else await _open_room_task(
                s, principal, room, task_id, title, body, client_task_id, **routing)
            return {"task_id": task_id, "client_task_id": client_task_id, "status": status,
                    "revision": await repo.revision_of(s, room, task_id), "created": True}
    return await _replay(principal, client_task_id, digest, title, body, files, **routing)
