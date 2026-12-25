"""Журнал того, что код записал в `fin_explanations` сам, и отмена владельца (миграция 139, FIN-07).

Код применяет правило из ответа владельца к новой похожей операции без подтверждения. Каждое применение, отмена
владельцем и снятие при отзыве правила ложатся сюда строкой. Отменённое владельцем код по той же операции и тому же
правилу больше не применяет. `fin_transactions` не пишется, ручные правки владельца (`edited_by_owner`) не снимаются.
"""

from __future__ import annotations

from sqlalchemy import DateTime, bindparam, text

from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

TABLE = "fin_auto_journal"
BY_RULE = "owner_rule"  # explained_by строки, которую записал код по правилу из ответа владельца
APPLIED, UNDONE, REVOKED = "applied", "undone", "revoked"


async def ready(s) -> bool:
    """Миграция 139 накатана."""
    if s.bind.dialect.name == "postgresql":
        return bool(await s.scalar(text(f"SELECT to_regclass('{TABLE}') IS NOT NULL")))
    return bool(await s.scalar(text(f"SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '{TABLE}'")))


async def record(s, tx_id: int, rule: str, action: str, explanation: str | None = None,
                 run_id: str | None = None) -> None:
    """Строка журнала в транзакции вызывающего: запись и её след коммитятся вместе."""
    await s.execute(text(
        f"INSERT INTO {TABLE} (tx_id, rule, action, explanation, run_id, at) VALUES (:t, :r, :a, :e, :run, :at)"),
        {"t": tx_id, "r": rule, "a": action, "e": explanation, "run": run_id, "at": utc_naive_now()})


async def undone(s, tx_ids: list[int]) -> set[tuple[int, str]]:
    """Какие пары (операция, правило) владелец отменил: по ним код больше ничего не записывает."""
    if not tx_ids:
        return set()
    stmt = text(f"SELECT tx_id, rule FROM {TABLE} WHERE action = :a AND tx_id IN :ids").bindparams(
        bindparam("ids", expanding=True))
    return {(r.tx_id, r.rule) for r in (await s.execute(stmt, {"a": UNDONE, "ids": sorted(tx_ids)})).all()}


async def undo(tx_id: int) -> dict | None:
    """Отмена владельца: снимает объяснение, которое код записал сам. Ручную правку и чужие записи не трогает.

    Возвращает снятое (правило и текст) или None: снимать нечего либо хранилище без 139."""
    async with get_session() as s:
        if not await ready(s):
            return None
        lock = " FOR UPDATE" if s.bind.dialect.name == "postgresql" else ""
        row = (await s.execute(text(
            "SELECT rule, explanation FROM fin_explanations"
            f" WHERE tx_id = :t AND explained_by = :by AND NOT edited_by_owner{lock}"), {"t": tx_id, "by": BY_RULE})).first()
        if row is None:
            return None
        await s.execute(text("DELETE FROM fin_explanations WHERE tx_id = :t AND explained_by = :by AND NOT edited_by_owner"),
                        {"t": tx_id, "by": BY_RULE})
        await record(s, tx_id, row.rule, UNDONE, row.explanation)
        await s.commit()
    return {"tx_id": tx_id, "rule": row.rule, "explanation": row.explanation}


async def withdraw_rule(s, rule: str) -> int:
    """Правило отозвано: всё, что код записал по нему сам, снимается в транзакции отзыва. Ручные правки остаются."""
    if not await ready(s):
        return 0
    found = (await s.execute(text(
        "SELECT tx_id, explanation FROM fin_explanations WHERE rule = :r AND explained_by = :by AND NOT edited_by_owner"),
        {"r": rule, "by": BY_RULE})).all()
    for row in found:
        await s.execute(text("DELETE FROM fin_explanations WHERE tx_id = :t AND explained_by = :by AND NOT edited_by_owner"),
                        {"t": row.tx_id, "by": BY_RULE})
        await record(s, row.tx_id, rule, REVOKED, row.explanation)
    return len(found)


async def entries(limit: int = 200) -> list[dict]:
    """Журнал для владельца, свежие сверху. Без 139 пусто."""
    async with get_session() as s:
        if not await ready(s):
            return []
        rows = (await s.execute(text(
            f"SELECT id, tx_id, rule, action, explanation, run_id, at FROM {TABLE} ORDER BY id DESC LIMIT :n")
            .columns(at=DateTime()), {"n": limit})).all()
    return [dict(r._mapping) for r in rows]
