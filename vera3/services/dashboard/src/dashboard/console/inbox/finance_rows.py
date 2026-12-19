"""Операции Финансов в ленте Входящих: строка с отметкой tx_id, из неё работает действие «Транзакция»."""
from __future__ import annotations

from vera_shared.inbox import repo
from vera_shared.inbox.contracts import InboxItem
from vera_shared.inbox.finance_intake import KIND
from vera_shared.inbox.finance_source import SOURCE_LABELS, enabled, visible

LIMIT = 20


def row(item: InboxItem, live: dict) -> dict:
    at = item.received_at.isoformat(timespec="microseconds") + "Z"
    label = SOURCE_LABELS.get(item.source or "", item.source or "")
    return {"id": f"tx:{item.id}", "at": at, "source": item.source, "title": f"{label} · {live["account"]}",
            "text": live["text"], "decision": "action", "importance": None, "project": None, "topics": [],
            "context": [], "reason": "Новая операция по счёту", "memory": "Операция сохранена в Финансах",
            "task": None, "can_create": False,
            "mark": {"item_id": item.id, "system": item.source, "account": live["account"], "reaction": item.reaction,
                     "status": item.status, "decision_ms": item.decision_ms, "sla_state": item.sla_state,
                     "decided_by": item.decided_by, "tx_id": item.tx_id, "expected": False}}


async def rows(source: str, decision: str, q: str) -> list[dict]:
    """Первая страница: последние операции. Выключено флагом FINANCE_INBOX — пусто."""
    if not enabled() or source not in ("", "mono", "bybit") or decision not in ("", "action"):
        return []
    items = [i for i in await repo.recent(kind=KIND, limit=LIMIT) if source in ("", i.source)]
    live = await visible([i.tx_id for i in items if i.tx_id])  # вне личного контура — строка не показывается
    shown = [row(i, live[i.tx_id]) for i in items if i.tx_id in live]
    return [r for r in shown if q.casefold() in (r["title"] + " " + r["text"]).casefold()]
