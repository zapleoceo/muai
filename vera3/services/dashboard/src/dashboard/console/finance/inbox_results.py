"""Результаты F5 и F8 для уже видимых операций. Каждая миграция независима."""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import bindparam, inspect, text
from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.finance import explain_repo
from vera_shared.inbox.contracts import InboxItem

from dashboard.event_text import one_line


async def _available(table: str) -> bool:
    async with get_session() as session:
        return await (await session.connection()).run_sync(lambda conn: inspect(conn).has_table(table))


async def _reviews(items: dict[str, InboxItem]) -> dict[int, str]:
    if not flags.on("FINANCIER") or not await _available("financier_seen"):
        return {}
    stmt = text("SELECT subject, fingerprint, outcome FROM financier_seen WHERE subject IN :keys").bindparams(
        bindparam("keys", expanding=True))
    async with get_session() as session:
        rows = (await session.execute(stmt, {"keys": list(items)})).all()
    results = {}
    for subject, fingerprint, outcome in rows:
        item = items[subject]
        # Контракт F8 suggestions.fingerprint(tx_id, summary). Старая квитанция не годится после изменения.
        payload = json.dumps((item.tx_id, item.summary), sort_keys=True).encode()
        if hashlib.sha256(payload).hexdigest()[:32] != fingerprint:
            continue
        if outcome == "done":
            results[item.id] = "Финансист завершил разбор"
        elif outcome == "error":
            results[item.id] = "Финансист не завершил разбор"
    return results


async def results(items: list[InboxItem], visible: dict[int, dict], refs: set[str]) -> dict[int, str]:
    selected = {f"inbox:{i.id}": i for i in items if i.source_kind == "transaction"
                and i.reaction == "to_finance" and i.tx_id in visible}
    if not selected:
        return {}
    found = await _reviews(selected)
    if flags.on("FINANCE_EXPLAIN") and await _available("fin_explanations"):
        ids = [i.tx_id for i in selected.values() if i.tx_id is not None]
        explanations = await explain_repo.visible_explanations(ids, refs)
        for item in selected.values():
            details = explanations.get(item.tx_id) if item.tx_id is not None else None
            if details and details["status"] == "explained" and details["explanation"]:
                author = {"owner": "Владелец", "rule": "Правило", "owner_rule": "Ваше правило", "code": "Решил код"}.get(details["explained_by"], "Финансы")
                description = one_line(details["explanation"], 240)
                found[item.id] = " · ".join(filter(None, (found.get(item.id), f"{author} — {description}")))
    return found
