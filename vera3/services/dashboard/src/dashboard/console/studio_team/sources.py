"""Narrow read adapters for agents. No server credentials, message bodies or MCP execution."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import HTTPException
from vera_shared import control
from vera_shared.db.engine import get_session

from dashboard.console import studio_broker
from dashboard.console.connectors import connector_list
from dashboard.console.overview import overview
from dashboard.console.queue_view import queue_view
from dashboard.console.sla import sla_view
from dashboard.console.studio_team import repo
from dashboard.source_registry import BY_KEY

# Те же группы, что у Офиса (static/js/connector-states.js): иначе плитка «Источники»
# на столе и экран «Коннекторы» по-разному считали бы сбои.
CONNECTED = frozenset({"connected", "partial", "online"})
ATTENTION = frozenset({"expired", "error", "partial", "unknown", "stale", "disconnected", "pairing"})
HOW = {"listener": BY_KEY["voice"].how, "whatsapp": "Приёмник на сервере, личный аккаунт",
       "zalo": "Официальный аккаунт Zalo (OA)",
       "zalo_personal": "Приёмник на сервере, личный аккаунт"}


def source_row(row: dict[str, Any]) -> dict[str, Any]:
    """Только состояние для чтения: ни ссылок входа, ни счётчиков аккаунтов."""
    key, state = row["key"], row.get("state") or "unknown"
    return {"key": key, "id": row.get("id"), "title": row["title"], "state": state,
            "connected": state in CONNECTED, "broken": state in ATTENTION - CONNECTED,
            "how": BY_KEY[key].how if key in BY_KEY else HOW.get(key, ""),
            "last_seen": row.get("last_seen") or row.get("last_received")}


async def inputs() -> list[dict[str, Any]]:
    """Список Офиса → Коннекторы: у Веры и Офиса один реестр источников."""
    return [source_row(row) for row in await connector_list()]


async def runtime() -> dict[str, Any]:
    paused, hourly, sources = await asyncio.gather(
        control.is_backfill_paused(), control.get_backfill_max_per_hour(), inputs())
    return {"paused": paused, "hourly": hourly, "sources": sources}


async def hub() -> dict[str, Any]:
    async with get_session() as s:
        return await repo.hub_rows(s)


async def office() -> dict[str, Any]:
    queue = await queue_view("work")
    states: dict[str, int] = {}
    for item in queue.items:
        states[item.state] = states.get(item.state, 0) + 1
    return {"counts": queue.counts, "states": states}


async def performance() -> dict[str, Any]:
    return (await sla_view(7)).model_dump()


async def activity() -> list[dict[str, Any]]:
    return [
        {"hour": p.hour.isoformat(), "created": p.created, "done": p.done}
        for p in (await overview()).flow
    ]


async def access() -> list[dict[str, Any]]:
    return [
        {k: r[k] for k in ("project", "slug", "enabled", "health", "tool_count")}
        for r in (await hub())["endpoints"]
        if r["project"] in ("vera", "aib")
    ]


async def spend() -> dict[str, Any]:
    data = await studio_broker.usage()
    return {k: data[k] for k in ("total", "limits", "by_capability", "by_day")}


READERS = {
    "queue": office,
    "sla": performance,
    "activity": activity,
    "sources": runtime,
    "hub": access,
    "usage": spend,
    "pool": studio_broker.pool,
}


async def collect(keys: list[str]) -> dict[str, Any]:
    if any(key not in READERS for key in keys):
        raise HTTPException(422, "Неизвестный источник")
    data = {}
    for key in keys:
        try:
            data[key] = await READERS[key]()
        except Exception as error:
            raise HTTPException(
                502, f"Не удалось прочитать источник {key}. Чтение повторится"
            ) from error
    encoded = json.dumps(data, ensure_ascii=False, default=str)
    if len(encoded) > 30000:
        # A JSON string remains valid even when the source ends inside an object or an escape.
        text = encoded[:30000]
        while len(json.dumps({"truncated": True, "text": text}, ensure_ascii=False)) > 30000:
            text = text[:-max(1, len(text) // 10)]
        return {"truncated": True, "text": text}
    return data
