"""Адаптеры ввода-вывода: финансовые входящие (reaction=to_finance) и контекст Веры (V1, brain-search)."""
from __future__ import annotations

import os
from typing import Any

import httpx
from sqlalchemy import text
from vera_shared.db.engine import get_session

from dashboard.console.financier.deps import Unavailable, rows

VERA_DEADLINE_S = 3.0


# --- Входящие: финансовые входящие от диспетчера (reaction=to_finance), только чтение ----------
# inbox_items — копия KV (триггер 091); закрывает входящее путь диспетчера через KV, а не Финансист.

async def finance_inbox(after_id: int = 0, limit: int = 20) -> list[dict[str, Any]]:
    """По курсору id: пропущенное или ещё открытое входящее не держит голову очереди."""
    async with get_session() as s:
        return rows(await s.execute(text(
            "SELECT id, tx_id, summary, status FROM inbox_items WHERE reaction = 'to_finance'"
            " AND status <> 'closed' AND id > :after ORDER BY id LIMIT :limit"), {"after": after_id, "limit": limit}))


async def inbox_count() -> int:
    async with get_session() as s:
        return int(await s.scalar(text(
            "SELECT count(*) FROM inbox_items WHERE reaction = 'to_finance' AND status <> 'closed'")) or 0)


# --- V1: контекст Веры (brain-search) ---------------------------------------------------------

def _vera() -> tuple[str, str] | None:
    secret = os.environ.get("INTERNAL_SECRET", "")
    return (os.environ.get("SEARCH_URL", "http://brain-search:8000").rstrip("/"), secret) if secret else None


def vera_configured() -> bool:
    return _vera() is not None


async def vera_post(path: str, payload: dict[str, Any]) -> dict[str, Any] | Unavailable:
    conf = _vera()
    if conf is None:
        return Unavailable("V1", "INTERNAL_SECRET не задан")
    try:
        async with httpx.AsyncClient(timeout=VERA_DEADLINE_S) as http:
            r = await http.post(conf[0] + path, json=payload, headers={"X-Internal-Secret": conf[1]})
    except httpx.HTTPError as e:
        return Unavailable("V1", type(e).__name__)
    if r.status_code != 200:
        return Unavailable("V1", f"HTTP {r.status_code}")
    return r.json()
