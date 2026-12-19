"""Финансовые входящие (reaction=to_finance): только чтение."""
from __future__ import annotations

from typing import Any

from sqlalchemy import text
from vera_shared.db.engine import get_session

from dashboard.console.financier.deps import rows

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
