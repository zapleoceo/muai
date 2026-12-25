"""Office intake: создание задачи (идемпотентно по client_task_id) и достройка
задачи с картинками после загрузки вложений."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.exc import IntegrityError

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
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
from vera_shared.redact import redact_secrets
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.messages import post_message
from vera_shared.room.tasks import open_task

BODY_ACTION_CHARS = 1500
#: status ответа приёма, когда вход относится к IT STEP и карточка не заводится
JIRA_ONLY_STATUS = "jira_only"


async def _resolve_existing(principal: OfficePrincipal, client_task_id: str, digest: str,
                            ) -> tuple[dict[str, Any], bool]:
    """(ответ, задача комнаты есть). Чужое содержимое — payload_mismatch."""
    async with get_session() as s:
        row = await repo.origin_by_client(s, principal.name, client_task_id)
        if row is None:
            raise IntakeBusy("client_task_id is being created, retry")
        if row.payload_hash != digest:
            raise IntakeConflict("payload_mismatch",
                                 "client_task_id already used with a different payload")
        task = await s.get(RoomTaskRow, (row.room, row.task_id))
        return ({"task_id": row.task_id, "client_task_id": client_task_id,
                 "status": task.status if task else "pending_media", "created": False,
                 "revision": await repo.revision_of(s, row.room, row.task_id)}, task is not None)


async def _open_room_task(principal: OfficePrincipal, room: str, task_id: str, title: str,
                          body: str, client_task_id: str,
                          image_indexes: list[int] | None = None, *,
                          priority: int | None = None, assignee: str | None = None,
                          suggested: str | None = None,
                          refs: list[dict[str, str]] | None = None) -> None:
    """Единственное место записи карточки приёма. Origin сюда не передаётся."""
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
    await open_task(
        room=room, task_id=task_id, agent=principal.name, title=title[:MAX_TITLE], paths=None,
        project=principal.project, priority=priority, auto_pickup=pickup, responsible=receiver,
        waiting_reason=None if pickup else manual, require_assignment=True,
        next_action=(f"{clean[:BODY_ACTION_CHARS]}\n\n{note}" if note
                     else clean[:NEXT_ACTION_MAX]),
        refs=[{"kind": "source", "ref": f"office:{principal.name}:{client_task_id}"},
              *(refs or [])])
    if assignee or suggested:  # адресную просьбу отправляет вызывающий (request_pickup)
        return
    await post_message(room=room, message_id=task_id, from_agent=principal.name,
                       to_agent=DASHBOARD_UPLOAD_RECEIVER if dashboard_upload else None,
                       task_id=task_id, status="request",
                       body=f"{clean}\n\n{note}" if image_indexes else clean)


async def complete_image_task(principal: OfficePrincipal, room: str, task_id: str,
                              attachments: list[dict[str, Any]]) -> bool:
    if not await images.all_images_stored(room, task_id, attachments):
        return False
    async with get_session() as s:
        origin = await repo.origin_of(s, task_id)
        if (origin is None or origin.creator_principal != principal.name
                or origin.creator_project != principal.project or origin.room != room):
            raise IntakeNotFound("task not found")
        title, body = origin.pending_title, origin.pending_body
        client_task_id = origin.client_task_id
    if title is None or body is None:
        raise IntakeConflict("payload_mismatch", "image task has no pending content")
    await _open_room_task(principal, room, task_id, title, body, client_task_id,
                          list(images.expected_images(attachments)))
    return True


async def create_task(principal: OfficePrincipal, client_task_id: str, title: str, body: str,
                      origin: dict[str, Any], result_recipient: dict[str, Any],
                      causation_id: str | None = None, context: dict[str, Any] | None = None,
                      attachments: list[dict[str, Any]] | None = None, *,
                      task_id: str | None = None, priority: int | None = None,
                      assignee: str | None = None,
                      suggested: str | None = None,
                      refs: list[dict[str, str]] | None = None) -> dict[str, Any]:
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
    async with get_session() as s:
        known = await repo.origin_by_client(s, principal.name, client_task_id)
    if known is not None:
        existing, has_task = await _resolve_existing(principal, client_task_id, digest)
        if not has_task:  # сбой между origin и задачей: достраиваем, а не дублируем
            if images.expected_images(files):
                if await complete_image_task(principal, room, existing["task_id"], files):
                    existing["status"] = "open"
            else:
                await _open_room_task(principal, room, existing["task_id"], title, body,
                                      client_task_id, priority=priority, assignee=assignee,
                                      suggested=suggested, refs=refs)
                existing["status"] = "open"
        return existing
    task_id = task_id or f"{TASK_PREFIX}{uuid.uuid4()}"
    try:
        async with get_session() as s:
            await repo.insert_origin(
                s, room=room, task_id=task_id, creator_principal=principal.name,
                creator_project=principal.project,
                client_task_id=client_task_id, payload_hash=digest, origin=origin,
                result_recipient=recipient, context=ctx, attachments=files,
                pending_title=title if images.expected_images(files) else None,
                pending_body=body if images.expected_images(files) else None,
                correlation_id=f"{room}/{task_id}",
                causation_id=causation_id)
    except IntegrityError:
        return (await _resolve_existing(principal, client_task_id, digest))[0]
    if images.expected_images(files):
        return {"task_id": task_id, "client_task_id": client_task_id,
                "status": "pending_media", "revision": 0, "created": True}
    try:
        await _open_room_task(principal, room, task_id, title, body, client_task_id,
                              priority=priority, assignee=assignee, suggested=suggested, refs=refs)
    except Exception:
        async with get_session() as s:
            await repo.drop_origin(s, room, task_id)
        raise
    async with get_session() as s:
        return {"task_id": task_id, "client_task_id": client_task_id, "status": "open",
                "revision": await repo.revision_of(s, room, task_id), "created": True}
