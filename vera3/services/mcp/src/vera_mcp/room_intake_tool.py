"""MCP-инструмент комнаты: идемпотентный приём задачи из чата агента через office intake.

Тот же `intake.create_task`, что у `POST /office/v1/tasks`, но принципал — уже
аутентифицированный актор комнаты (OAuth/ROOM_TOKENS), а не сервисный токен:
у dot его нет, и заводить новый секрет ради приёма нельзя (как у `room_task_attest`).
"""
from __future__ import annotations

import re
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.office import intake
from vera_shared.office.acl import DASHBOARD_UPLOAD_PRINCIPAL, OfficePrincipal
from vera_shared.office.intake_input import MAX_BODY, MAX_TITLE, InvalidInput
from vera_shared.office.task_intake import submit

from vera_mcp.auth import client_of, load_office_registry
from vera_mcp.room_common import Project, _room

_ACTOR_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
#: `is_owner_message` поднимает задачи `veranda_bot` до владельца; актор комнаты
#: с таким именем не должен унаследовать это доверие, даже при пустом реестре.
_RESERVED = frozenset({"veranda_bot", DASHBOARD_UPLOAD_PRINCIPAL.name})


def room_principal(actor: str, project: str) -> OfficePrincipal:
    """Принципал intake из актора комнаты; имя сервисного принципала не занять."""
    reserved = _RESERVED | {p.name for p in load_office_registry().values()}
    if not _ACTOR_RE.match(actor) or actor == "unknown" or actor in reserved:
        raise PermissionError("room_task_intake needs an authenticated room agent")
    return OfficePrincipal(name=actor, project=project)


async def room_task_intake(
    client_task_id: Annotated[str, Field(min_length=1, max_length=128)],
    title: Annotated[str, Field(min_length=1, max_length=MAX_TITLE)],
    body: Annotated[str, Field(min_length=1, max_length=MAX_BODY)],
    origin: dict[str, str | int], result_recipient: dict[str, str | int], ctx: Context,
    project: Project = "Vera",
) -> dict[str, Any]:
    """Принять поручение из чата как задачу Office: client_task_id = id исходного сообщения (например Sentinel_…), body — только само поручение, без истории. Повтор с тем же содержимым — та же задача (created=false), другое содержимое — ошибка payload_mismatch. Создатель — твой агент комнаты. Idempotent chat intake."""
    principal = room_principal(client_of(ctx), project)
    _room(intake.office_room())
    try:
        return await submit(principal, key=client_task_id, title=title, body=body,
                            origin=origin, result_recipient=result_recipient)
    except intake.IntakeConflict as e:
        raise ValueError(f"{e.code}: {e}") from e
    except intake.IntakeBusy as e:
        raise ValueError(f"in_progress: {e}; retry with the same payload") from e
    except InvalidInput as e:
        raise ValueError(f"invalid_request: {e}") from e


INTAKE_TOOLS = (room_task_intake,)
