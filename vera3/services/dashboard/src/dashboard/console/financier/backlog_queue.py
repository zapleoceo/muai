"""Очередь неразобранных операций. Повод для разбора вычисляет сам запрос, полного обхода разобранных нет.

Поводы: new — не разбиралась; error — был сбой; changed — изменилась сама операция или ответ владельца;
explained — появилось объяснение F5; owner_rule — новое правило владельца подходит к операции;
receipt — подтверждён чек; document — в Вере появилась та же сумма; rules — модель решала по прежним правилам.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Numeric, bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.events.visibility import not_hidden_sql
from vera_shared.inbox.finance_source import POSTINGS
from vera_shared.projects.source_identity import veranda_mail_pattern

from dashboard.console.financier.deps import has_table, personal_event_sql, rows
from dashboard.console.financier.suggestions import MAX_ATTEMPTS, RETRY_AFTER
from dashboard.console.studio_team import repo

STATE = "finance_backlog"
NEEDS = ("fin_transactions", "financier_seen", "financier_suggestions", "console_studio_items")
SIMILAR_IDS = 200


async def ready() -> bool:
    return all([await has_table(name) for name in NEEDS])


async def state() -> dict[str, Any]:
    if not await has_table("console_studio_items"):
        return {}
    async with get_session() as s:
        return await repo.get_body(s, STATE, "self", lock=False) or {}


async def save_state(body: dict[str, Any]) -> None:
    async with get_session() as s:
        await repo.upsert(s, STATE, "self", body)
        await s.commit()


async def _due(s: Any) -> str:
    """Причина стоять в очереди или NULL. Необязательные таблицы F5, V2 и D3 добавляют поводы, когда они есть."""
    visible = f"{not_hidden_sql('e')} AND {personal_event_sql(s)}"
    find = "instr" if s.get_bind().dialect.name == "sqlite" else "strpos"
    cases = ["WHEN s.subject IS NULL THEN 'new'", "WHEN s.outcome <> 'done' THEN 'error'",
             "WHEN t.updated_at > s.updated_at THEN 'changed'"]
    if await has_table("fin_explanations"):
        cases.append("WHEN EXISTS (SELECT 1 FROM fin_explanations x WHERE x.tx_id = t.id"
                     " AND x.explained_at > s.updated_at) THEN 'explained'")
    if await has_table("fin_explain_rules"):
        cases.append("WHEN EXISTS (SELECT 1 FROM fin_explain_rules r WHERE NOT r.archived AND r.created_at > s.updated_at"
                     f" AND {find}(lower(coalesce(t.counterparty_raw, '') || ' ' || coalesce(t.description, '')),"
                     " lower(r.pattern)) > 0) THEN 'owner_rule'")
    if await has_table("fin_tx_links"):
        cases.append("WHEN EXISTS (SELECT 1 FROM fin_tx_links l JOIN events e ON e.id = l.event_id"
                     f" WHERE l.tx_id = t.id AND l.kind = 'receipt' AND {visible} AND NOT EXISTS (SELECT 1"
                     " FROM financier_seen k WHERE k.subject = 'receipt:' || CAST(t.id AS TEXT) || ':'"
                     " || CAST(l.event_id AS TEXT))) THEN 'receipt'")
    if await has_table("event_money"):
        cases.append("WHEN EXISTS (SELECT 1 FROM event_money m JOIN events e ON e.id = m.event_id"
                     " WHERE m.amount = abs(t.amount) AND upper(m.currency) = upper(t.currency)"
                     f" AND m.created_at > s.updated_at AND {visible}) THEN 'document'")
    cases.append("WHEN s.fingerprint LIKE 'm%' AND s.fingerprint NOT LIKE :version THEN 'rules'")
    return (
        "SELECT t.id, t.at, CASE " + " ".join(cases) + " END AS reason,"
        " CASE WHEN (s.outcome <> 'done' AND s.attempts >= :attempts AND s.updated_at > :retry)"
        " OR EXISTS (SELECT 1 FROM financier_seen f WHERE f.subject = 'retry:tx:' || CAST(t.id AS TEXT)"
        " AND f.outcome <> 'done' AND f.attempts >= :attempts AND f.updated_at > :retry) THEN 1 ELSE 0 END AS held"
        " FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
        " LEFT JOIN financier_seen s ON s.subject = 'tx:' || CAST(t.id AS TEXT)"
        " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds")


def _params(refs: set[str], version: str, now: datetime) -> dict[str, Any]:
    return {"refs": sorted(refs), "kinds": list(POSTINGS), "version": f"m{version}:%", "attempts": MAX_ATTEMPTS,
            "retry": now - RETRY_AFTER, "veranda_mail_pattern": veranda_mail_pattern()}


def _bound(sql: str, params: dict[str, Any]) -> Any:
    return text(sql).bindparams(bindparam("refs", expanding=True), bindparam("kinds", expanding=True)), {
        k: v for k, v in params.items() if f":{k}" in sql}


async def due(refs: set[str], version: str, now: datetime, *, fresh: datetime, after: int = 0,
              limit: int = 50) -> list[int]:
    """Следующая пачка по кругу от курсора. Свежие новые операции разбирает дневной проход."""
    if not refs:
        return []
    async with get_session() as s:
        stmt, params = _bound(
            f"SELECT id FROM ({await _due(s)}) q WHERE reason IS NOT NULL AND held = 0"
            " AND (reason NOT IN ('new', 'error') OR at < :fresh)"
            " ORDER BY CASE WHEN id > :after THEN 0 ELSE 1 END, id LIMIT :limit",
            {**_params(refs, version, now), "fresh": fresh, "after": after, "limit": limit})
        return list((await s.execute(stmt.bindparams(bindparam("fresh", type_=DateTime(timezone=True))),
                                     params)).scalars())


async def progress(refs: set[str], version: str, now: datetime) -> dict[str, Any]:
    if not refs:
        return {"total": 0, "done": 0, "left": 0, "reasons": {}}
    async with get_session() as s:
        stmt, params = _bound(
            "SELECT CASE WHEN held = 1 AND reason IS NOT NULL THEN 'retry_later' ELSE reason END AS why, count(*) AS n"
            f" FROM ({await _due(s)}) q GROUP BY 1", _params(refs, version, now))
        found = {why: int(n) for why, n in await s.execute(stmt, params)}
    done = found.pop(None, 0)
    left = sum(found.values())
    return {"total": done + left, "done": done, "left": left, "reasons": dict(sorted(found.items()))}


async def similar(refs: set[str], tx: dict[str, Any]) -> dict[str, Any] | None:
    """Операции того же контрагента, валюты и направления: ответ на одну относится ко всем."""
    sign = ">" if float(tx["amount"]) > 0 else "<"
    base = (" FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
            " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds AND upper(t.currency) = upper(:currency)"
            f" AND t.amount {sign} 0 AND lower(trim(t.counterparty_raw)) = lower(trim(:name))")
    params = {"refs": sorted(refs), "kinds": list(POSTINGS), "currency": tx.get("currency"),
              "name": tx["counterparty_raw"]}
    async with get_session() as s:
        stmt, bound = _bound("SELECT count(*) AS count, min(abs(t.amount)) AS amount_min,"
                             " max(abs(t.amount)) AS amount_max, min(t.day) AS first_day, max(t.day) AS last_day" + base,
                             params)
        columns = {"amount_min": Numeric(38, 8), "amount_max": Numeric(38, 8)}
        total = rows(await s.execute(stmt.columns(**columns), bound))[0]
        if total["count"] < 2:
            return None
        stmt, bound = _bound(f"SELECT t.id{base} ORDER BY t.id LIMIT {SIMILAR_IDS}", params)
        return {**total, "tx_ids": list((await s.execute(stmt, bound)).scalars())}
