"""Операции Финансов в ленте Входящих: строка с отметкой tx_id, из неё работает действие «Транзакция»."""
from __future__ import annotations

from vera_shared.inbox import repo
from vera_shared.inbox.contracts import InboxItem
from vera_shared.inbox.finance_intake import KIND
from vera_shared.inbox.finance_source import SOURCE_LABELS, shown, visible
from vera_shared.inbox.routing import TRANSACTION_RULE

from dashboard.console.finance import inbox_results, scope

LIMIT = 100


def row(item: InboxItem, live: dict) -> dict:
    at = (item.received_at or item.occurred_at or item.updated_at).isoformat(timespec="microseconds") + "Z"
    label = SOURCE_LABELS.get(item.source or "", item.source or "")
    return {"id": f"tx:{item.id}", "at": at, "source": "finance", "title": f"{label} · {live["account"]}",
            "text": live["text"], "decision": "action", "importance": None, "project": None, "topics": [],
            "context": [], "reason": "Передано в очередь Финансиста" if item.reaction == TRANSACTION_RULE.reaction
            else "Операция по счёту", "memory": "Операция сохранена в Финансах",
            "task": None, "can_create": False,
            "mark": {"item_id": item.id, "system": item.source, "account": live["account"], "reaction": item.reaction,
                     "status": item.status, "decision_ms": item.decision_ms, "sla_state": item.sla_state,
                     "decided_by": item.decided_by, "tx_id": item.tx_id, "expected": False}}


async def rows(source: str, decision: str, q: str) -> list[dict]:
    """Последние операции личного контура. Выключено флагом FINANCE_INBOX (или он неверен) — пусто."""
    if not shown() or source not in ("", "finance") or decision not in ("", "action"):
        return []
    items = await repo.recent(kind=KIND, limit=LIMIT)
    refs = await scope.confirmed_refs()
    live = await visible([i.tx_id for i in items if i.tx_id], refs)
    results = await inbox_results.results(items, live, refs)
    found = [row(i, live[i.tx_id]) for i in items if i.tx_id in live]
    for entry in found:
        if result := results.get(entry["mark"]["item_id"]):
            entry["reason"] = result
    return [r for r in found if q.casefold() in " ".join((r["title"], r["text"], r["reason"])).casefold()]
