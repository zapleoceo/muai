"""Финансовые входящие (reaction=to_finance): только чтение."""
from __future__ import annotations

from typing import Any

from sqlalchemy import text
from vera_shared.db.engine import get_session

from dashboard.console.financier.deps import has_table, rows
from dashboard.console.financier.suggestions import MAX_ATTEMPTS

# --- Входящие: финансовые входящие от диспетчера (reaction=to_finance), только чтение ----------
# inbox_items — копия KV (триггер 091); закрывает входящее путь диспетчера через KV, а не Финансист.
_UNSETTLED = (
    "tx_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM financier_seen seen"
    " WHERE seen.subject = 'inbox:' || CAST(i.id AS TEXT)"
    " AND (seen.outcome = 'done' OR seen.attempts >= :max_attempts))"
)

async def finance_inbox(after_id: int = 0, limit: int = 20) -> list[dict[str, Any]]:
    """Брать новые входящие и финансовые квитанции без завершённого разбора."""
    cursor_predicate = "id > :after"
    if await has_table("financier_seen"):
        cursor_predicate += f" OR ({_UNSETTLED})"
    async with get_session() as s:
        return rows(await s.execute(text(
            "SELECT id, tx_id, summary, status FROM inbox_items i WHERE reaction = 'to_finance'"
            f" AND status <> 'closed' AND ({cursor_predicate}) ORDER BY id LIMIT :limit"),
            {"after": after_id, "limit": limit, "max_attempts": MAX_ATTEMPTS}))


async def inbox_count() -> int:
    pending = _UNSETTLED if await has_table("financier_seen") else "tx_id IS NOT NULL"
    async with get_session() as s:
        return int(await s.scalar(text(
            "SELECT count(*) FROM inbox_items i WHERE reaction = 'to_finance' AND status <> 'closed'"
            f" AND ({pending})"), {"max_attempts": MAX_ATTEMPTS}) or 0)
