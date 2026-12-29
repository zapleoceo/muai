"""«Доступ агентов»: права клиентов хаба по одному коннектору. Токены и их хеши сюда не читаются."""
from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from fastapi import HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.hub import access_log
from vera_shared.hub.names import (
    EXACT_GRANT_UPSTREAMS,
    WRITE_GRANT_UPSTREAMS,
    Level,
    split_connector,
)
from vera_shared.hub.repo_categories import list_categories
from vera_shared.hub.status import build_status
from vera_shared.redact_view import redact_view

from dashboard.console.vera.gate import WRITE, section_router
from dashboard.console.vera.hub_access_repo import (
    Inventory,
    StaleAccess,
    edit_access,
    read_access,
    shown,
)
from dashboard.console.vera.hub_access_rules import change_access, grant_all
from dashboard.console.vera.hub_catalog import visible_in_personal_hub

router = section_router()
LOG_ROWS = 100
NO_STORE = {"Cache-Control": "no-store"}
STALE = "Доступ или список коннекторов изменился. Проверьте и повторите"


class AccessTarget(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    client_id: Annotated[int, Field(ge=1, le=2**63 - 1)]
    room_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_rev: Annotated[int, Field(ge=0, lt=2**53)]


class AccessChange(AccessTarget):
    connector_id: str = Field(min_length=3, max_length=33)
    level: Level


@router.get("/hub/access")
async def vera_hub_access(response: Response) -> dict[str, Any]:
    response.headers.update(NO_STORE)
    clients, inventory = await read_access()
    status = build_status(await list_categories(), list(inventory.values()))
    groups = [{"id": group["id"], "title": group["title"],
               "connectors": [{"id": c["id"], "title": redact_view(c["title"]), "project": c["project"],
                               "state": c["state"], "error": c["error"],
                               "separate_write": c["id"] in WRITE_GRANT_UPSTREAMS,
                               "exact_only": c["id"] in EXACT_GRANT_UPSTREAMS} for c in group["connectors"]]}
              for group in status["categories"] if group["connectors"]]
    return {"categories": groups, "clients": clients}


def _log_entry(row: McpAuditRow) -> dict[str, Any]:
    """Перечень записан вместе с правкой: по нынешнему списку коннекторов история менялась бы задним числом."""
    old, new = ((side or {}).get("allow") or [] for side in (row.before, row.after))
    changes = [{**item, "title": redact_view(item["title"])} for item in (row.after or {}).get("changes", [])
               if visible_in_personal_hub(*split_connector(item["id"]))]
    return {"id": row.id, "at": row.created_at, "by": row.client, "action": row.tool,
            "subject": redact_view(row.args.get("name", "")), "changes": changes,
            "future": ("*" in new) if ("*" in new) != ("*" in old) else None}


@router.get("/hub/access/log")
async def vera_hub_access_log(response: Response) -> dict[str, Any]:
    """Последние изменения прав: клиенты хаба, агенты Веры и должности."""
    response.headers.update(NO_STORE)
    return {"entries": [_log_entry(row) for row in await access_log.recent(LOG_ROWS)]}


async def _edit(target: AccessTarget, change: Callable[[list[str], Inventory], list[str]]) -> dict[str, Any]:
    try:
        client = await edit_access(target.client_id, target.expected_rev, change, room_ref=target.room_ref)
        return {"client": client}
    except LookupError as error:
        raise HTTPException(404, "Агент не найден") from error
    except StaleAccess as error:
        raise HTTPException(409, STALE) from error


@router.post("/hub/access", dependencies=WRITE)
async def vera_hub_access_change(body: AccessChange, response: Response) -> dict[str, Any]:
    response.headers.update(NO_STORE)
    if body.level == "write" and body.connector_id not in WRITE_GRANT_UPSTREAMS:
        raise HTTPException(422, "У этого коннектора нет отдельного права на запись")

    def change(allow: list[str], inventory: Inventory) -> list[str]:
        if body.connector_id not in shown(inventory):
            raise HTTPException(404, "Коннектор не найден")
        return change_access(allow, body.connector_id, body.level, inventory)

    return await _edit(body, change)


@router.post("/hub/access/all", dependencies=WRITE)
async def vera_hub_access_all(body: AccessTarget, response: Response) -> dict[str, Any]:
    """Все нынешние коннекторы одним нажатием. Права `*` на будущие коннекторы это не даёт."""
    response.headers.update(NO_STORE)
    return await _edit(body, grant_all)
