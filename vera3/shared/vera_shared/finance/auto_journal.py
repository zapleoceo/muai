"""Журнал того, что код записал в `fin_explanations` сам, и отмена владельца (миграция 139, FIN-07).

Код применяет правило из ответа владельца к новой похожей операции без подтверждения. Каждое применение, отмена
владельцем и снятие при отзыве или сужении правила ложатся сюда строкой. Операцию, где владелец запись отменил или
предложение отклонил, код сам больше не объясняет никаким правилом. `fin_transactions` не пишется, ручные правки
владельца (`edited_by_owner`) не снимаются.

Порядок блокировок один для всех: строка операции, правило, документ контура, объяснение.
"""

from __future__ import annotations

from sqlalchemy import DateTime, bindparam, text

from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

TABLE = "fin_auto_journal"
BY_RULE = "owner_rule"  # explained_by строки, которую записал код по правилу из ответа владельца
APPLIED, UNDONE, REVOKED = "applied", "undone", "revoked"
BY_OWNER = f"('{UNDONE}', '{REVOKED}')"  # решения владельца; снятое откатом миграции (`rolled_back`) к ним не относится


async def columns(s, table: str) -> set[str]:
    if s.bind.dialect.name == "postgresql":
        return set((await s.execute(text(
            "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(:t) AND attnum > 0 AND NOT attisdropped"),
            {"t": table})).scalars())
    return {r[1] for r in (await s.execute(text(f"PRAGMA table_info({table})"))).all()}


def row_lock(s) -> str:
    """Блокировка строки `fin_transactions`, общая для ответа владельца, записи кода, отмены и чтения источника.
    В SQLite её нет.

    NO KEY: вставка объяснения по внешнему ключу не ждёт и не даёт взаимной блокировки с `bybit_sync`, который пишет
    документ контура позже строк."""
    return " FOR NO KEY UPDATE" if s.bind.dialect.name == "postgresql" else ""


async def ready(s) -> bool:
    """Миграция 139 накатана. Откат оставляет журнал, но убирает `auto_from`, поэтому сверяется колонка."""
    return "auto_from" in await columns(s, "fin_explain_rules")


async def record(s, tx_id: int, rule: str, action: str, explanation: str | None = None,
                 run_id: str | None = None) -> None:
    """Строка журнала в транзакции вызывающего: запись и её след коммитятся вместе."""
    await s.execute(text(
        f"INSERT INTO {TABLE} (tx_id, rule, action, explanation, run_id, at) VALUES (:t, :r, :a, :e, :run, :at)"),
        {"t": tx_id, "r": rule, "a": action, "e": explanation, "run": run_id, "at": utc_naive_now()})


async def undone(s, tx_ids: list[int] | None = None) -> set[tuple[int, str]]:
    """Операции и правила, запись которых снята: отменой владельца, отзывом или сужением правила. Без списка — все.

    Откат миграции сюда не входит: владелец ничего не отменял."""
    if tx_ids == []:
        return set()
    stmt, args = text(f"SELECT tx_id, rule FROM {TABLE} WHERE action IN {BY_OWNER}{'' if tx_ids is None else ' AND tx_id IN :ids'}"
                      ), {}
    if tx_ids is not None:
        stmt, args = stmt.bindparams(bindparam("ids", expanding=True)), {**args, "ids": sorted(tx_ids)}
    return {(r.tx_id, r.rule) for r in (await s.execute(stmt, args)).all()}


async def refused(s, tx_ids: list[int]) -> set[int]:
    """Операции, где запись кода снята или владелец отклонил предложение по правилу: само туда ничего не пишется."""
    found = {tx_id for tx_id, _ in await undone(s, tx_ids)}
    if tx_ids and await columns(s, "financier_suggestions"):
        found |= set((await s.execute(text(
            "SELECT tx_id FROM financier_suggestions WHERE kind = 'explanation' AND status = 'rejected'"
            " AND key LIKE 'owner\\_rule:%' ESCAPE '\\' AND COALESCE(decided_by, '') <> 'financier:revision'"
            " AND tx_id IN :ids").bindparams(bindparam("ids", expanding=True)), {"ids": sorted(tx_ids)})).scalars())
    return found


async def _lock_tx(s, tx_id: int) -> None:
    await s.execute(text(f"SELECT id FROM fin_transactions WHERE id = :t{row_lock(s)}"), {"t": tx_id})


async def allowed(s, tx_id: int, rule: str) -> bool:
    """Последняя сверка в транзакции записи. Операция и правило заняты до её конца: отмена, отзыв и сужение либо уже
    видны здесь, либо дождутся записи и снимут её."""
    await _lock_tx(s, tx_id)
    share = " FOR SHARE OF r" if s.bind.dialect.name == "postgresql" else ""
    live = await s.scalar(text(
        "SELECT r.id FROM fin_explain_rules r, fin_transactions t WHERE r.id = :r AND t.id = :t AND NOT r.archived"
        " AND (NOT r.narrowed OR r.account_id = t.account_id)"
        f" AND NOT COALESCE(t.status = 'explained' AND t.explained_by = 'owner', false){share}"),
        {"r": int(rule.partition(":")[2]), "t": tx_id})
    return live is not None and tx_id not in await refused(s, [tx_id])


async def undo_in(s, tx_id: int) -> dict | None:
    """Отмена в транзакции вызывающего. Строка операции занята: параллельная запись кода увидит отмену."""
    if not await ready(s):
        return None
    await _lock_tx(s, tx_id)
    row = (await s.execute(text(
        "DELETE FROM fin_explanations WHERE tx_id = :t AND explained_by = :by AND NOT edited_by_owner"
        " RETURNING rule, explanation"), {"t": tx_id, "by": BY_RULE})).first()
    if row is None:
        return None
    await record(s, tx_id, row.rule, UNDONE, row.explanation)
    return {"tx_id": tx_id, "rule": row.rule, "explanation": row.explanation}


async def undo(tx_id: int) -> dict | None:
    """Отмена владельца: снимает объяснение, которое код записал сам. Ручную правку и чужие записи не трогает.

    Возвращает снятое (правило и текст) или None: снимать нечего либо хранилище без 139."""
    async with get_session() as s:
        found = await undo_in(s, tx_id)
        await s.commit()
    return found


async def withdraw_rule(s, rule: str, *, other_accounts: bool = False) -> int:
    """Правило отозвано или сужено (`other_accounts` — только записи вне его счёта): записанное кодом снимается в той же
    транзакции. Ручные правки остаются."""
    if not await ready(s):
        return 0
    outside = (" AND tx_id IN (SELECT t.id FROM fin_transactions t JOIN fin_explain_rules r ON r.account_id <> t.account_id"
               " WHERE r.id = :id)") if other_accounts else ""
    gone = (await s.execute(text(
        "DELETE FROM fin_explanations WHERE rule = :r AND explained_by = :by AND NOT edited_by_owner"
        f"{outside} RETURNING tx_id, explanation"),
        {"r": rule, "by": BY_RULE, **({"id": int(rule.partition(":")[2])} if outside else {})})).all()
    for row in gone:
        await record(s, row.tx_id, rule, REVOKED, row.explanation)
    return len(gone)


async def entries(limit: int = 200) -> list[dict]:
    """Журнал для владельца, свежие сверху. Без 139 пусто."""
    async with get_session() as s:
        if not await ready(s):
            return []
        rows = (await s.execute(text(
            f"SELECT id, tx_id, rule, action, explanation, run_id, at FROM {TABLE} ORDER BY id DESC LIMIT :n")
            .columns(at=DateTime()), {"n": limit})).all()
    return [dict(r._mapping) for r in rows]
