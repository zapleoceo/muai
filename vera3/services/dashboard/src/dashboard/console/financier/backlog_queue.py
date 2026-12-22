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
from vera_shared.finance.explain_repo import OWNER_ANSWER
from vera_shared.inbox.finance_source import POSTINGS
from vera_shared.projects.source_identity import veranda_mail_pattern

from dashboard.console.financier.deps import has_table, personal_event_sql, rows
from dashboard.console.financier.suggestions import (
    EXPLAINED,
    MAX_ATTEMPTS,
    RETRY_AFTER,
    fingerprint,
)
from dashboard.console.studio_team import repo

STATE = "finance_backlog"
NEEDS = ("fin_transactions", "financier_seen", "financier_suggestions", "console_studio_items")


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


def _rule_sql(s: Any) -> str:
    """Живое правило владельца, чья подстрока есть в операции."""
    find = "instr" if s.get_bind().dialect.name == "sqlite" else "strpos"
    return ("SELECT 1 FROM fin_explain_rules r WHERE NOT r.archived"
            f" AND {find}(lower(coalesce(t.counterparty_raw, '') || ' ' || coalesce(t.description, '')),"
            " lower(r.pattern)) > 0")


async def _known(s: Any) -> str:
    """Операция объяснена: ответом владельца, записью F5 или живым правилом, по которому её разобрал код.

    При FINANCE_EXPLAIN=off записи F5 нет, есть отметка разбора. Правило сняли — операция снова без объяснения.
    """
    known = f"({OWNER_ANSWER})"
    if await has_table("fin_explanations"):
        known += " OR EXISTS (SELECT 1 FROM fin_explanations y WHERE y.tx_id = t.id)"
    if await has_table("fin_explain_rules"):
        known += f" OR (s.outcome = 'done' AND s.fingerprint LIKE '{EXPLAINED}:%' AND EXISTS ({_rule_sql(s)}))"
    return f"CASE WHEN {known} THEN 1 ELSE 0 END AS known"


async def _due(s: Any) -> str:
    """Причина стоять в очереди или NULL. Необязательные таблицы F5, V2 и D3 добавляют поводы, когда они есть."""
    visible = f"{not_hidden_sql('e')} AND {personal_event_sql(s)}"
    cases = ["WHEN s.subject IS NULL THEN 'new'", "WHEN s.outcome <> 'done' THEN 'error'",
             "WHEN t.updated_at > s.updated_at THEN 'changed'"]
    if await has_table("fin_explanations"):
        cases.append("WHEN EXISTS (SELECT 1 FROM fin_explanations x WHERE x.tx_id = t.id"
                     " AND x.explained_at > s.updated_at) THEN 'explained'")
    if await has_table("fin_explain_rules"):
        cases.append(f"WHEN EXISTS ({_rule_sql(s)} AND r.created_at > s.updated_at) THEN 'owner_rule'")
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
        f" {await _known(s)},"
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
              limit: int = 50, skip: set[int] | None = None) -> list[int]:
    """Следующая пачка по кругу от курсора. Свежие новые операции разбирает дневной проход.

    `skip` — операции, которые ждут ответа модели: они не занимают места в пачке.
    """
    if not refs:
        return []
    async with get_session() as s:
        stmt, params = _bound(
            f"SELECT id FROM ({await _due(s)}) q WHERE reason IS NOT NULL AND held = 0"
            " AND (reason NOT IN ('new', 'error') OR at < :fresh) AND id NOT IN :skip"
            " ORDER BY CASE WHEN id > :after THEN 0 ELSE 1 END, id LIMIT :limit",
            {**_params(refs, version, now), "fresh": fresh, "after": after, "limit": limit, "skip": sorted(skip or ())})
        return list((await s.execute(stmt.bindparams(
            bindparam("fresh", type_=DateTime(timezone=True)), bindparam("skip", expanding=True)), params)).scalars())


async def progress(refs: set[str], version: str, now: datetime) -> dict[str, Any]:
    """`done` — объяснены, `unknown` — проверены, но объяснения нет, `left` — ждут разбора."""
    if not refs:
        return {"total": 0, "done": 0, "unknown": 0, "left": 0, "reasons": {}}
    async with get_session() as s:
        stmt, params = _bound(
            "SELECT CASE WHEN held = 1 AND reason IS NOT NULL THEN 'retry_later'"
            " WHEN reason IS NOT NULL THEN reason WHEN known = 1 THEN '' ELSE 'unknown' END AS why, count(*) AS n"
            f" FROM ({await _due(s)}) q GROUP BY 1", _params(refs, version, now))
        found = {why: int(n) for why, n in await s.execute(stmt, params)}
    done, unknown = found.pop("", 0), found.pop("unknown", 0)
    left = sum(found.values())
    return {"total": done + unknown + left, "done": done, "unknown": unknown, "left": left, "reasons": dict(sorted(found.items()))}


def group_of(tx: dict[str, Any]) -> str | None:
    """Похожие — тот же контрагент, валюта и направление. Без контрагента группы нет."""
    name = " ".join((tx.get("counterparty_raw") or "").split()).casefold()
    if not name:
        return None
    side = "in" if float(tx["amount"]) > 0 else "out"
    return f"group:{fingerprint(name, side, (tx.get('currency') or '').upper())}"


async def _groups(refs: set[str]) -> dict[str, list[dict[str, Any]]]:
    """Операции по группам. Правило группы одно, `group_of`, SQL его не повторяет."""
    if not refs:
        return {}
    async with get_session() as s:
        stmt, params = _bound(
            "SELECT t.id, t.day, t.amount, t.currency, t.counterparty_raw, t.explained_at,"
            f" CASE WHEN {OWNER_ANSWER} THEN t.explanation END AS explanation, {await _known(s)}"
            " FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
            " LEFT JOIN financier_seen s ON s.subject = 'tx:' || CAST(t.id AS TEXT)"
            " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds AND t.counterparty_raw IS NOT NULL ORDER BY t.id",
            {"refs": sorted(refs), "kinds": list(POSTINGS)})
        found = rows(await s.execute(stmt.columns(amount=Numeric(38, 8), explained_at=DateTime()), params))
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in found:
        group = group_of(row)
        if group:
            groups.setdefault(group, []).append(row)
    return groups


async def answers(refs: set[str]) -> dict[str, tuple[dict[str, Any], dict[str, Any] | None]]:
    """Группы, где владелец объяснил хотя бы одну операцию: последний ответ и сводка ещё не объяснённых. Только чтение."""
    result = {}
    for group, found in (await _groups(refs)).items():
        given = [r for r in found if r["explanation"]]
        if given:
            answer = max(given, key=lambda r: (r["explained_at"] or datetime.min, r["id"]))
            result[group] = answer, _summary([r for r in found if not r["known"]])
    return result


async def similar(refs: set[str], tx: dict[str, Any]) -> dict[str, Any] | None:
    """Операции той же группы: ответ на одну относится ко всем."""
    group = group_of(tx)
    return _summary((await _groups(refs)).get(group, [])) if group else None


def _summary(found: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not found:
        return None
    amounts, days = [abs(r["amount"]) for r in found], [r["day"] for r in found]
    return {"count": len(found), "amount_min": min(amounts), "amount_max": max(amounts),
            "first_day": min(days), "last_day": max(days), "tx_ids": [r["id"] for r in found]}
