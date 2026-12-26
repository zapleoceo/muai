"""Объяснения операций (миграция 106) для чтения и экрана: флаг, наличие таблицы, показ в личном контуре."""

from __future__ import annotations

from sqlalchemy import bindparam, text

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal

OWNER_ANSWER = "t.status = 'explained' AND t.explained_by = 'owner'"


def enabled() -> bool:
    return flags.on("FINANCE_EXPLAIN")


async def storage_available(s) -> bool:
    if s.bind.dialect.name == "postgresql":
        return bool(await s.scalar(text("SELECT to_regclass('fin_explanations') IS NOT NULL")))
    return bool(await s.scalar(text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fin_explanations'")))


def explanation_join(available: bool) -> str:
    if not available:
        return ""
    # Правило владельца может записать explained_by='owner', но только ручная правка имеет edited_by_owner.
    return (" LEFT JOIN fin_explanations e ON e.tx_id = t.id AND ("
            f" NOT COALESCE(({OWNER_ANSWER}), false) OR "
            "(e.edited_by_owner AND (t.explained_at IS NULL OR e.explained_at > t.explained_at)))")


def explanation_field(column: str, available: bool) -> str:
    if available:
        return f"CASE WHEN e.tx_id IS NOT NULL THEN e.{column} ELSE t.{column} END"
    return f"t.{column}"


async def narrowed_rules(s, rules: set[str]) -> dict[str, dict]:
    """Правила записей `owner_rule:<id>` для показа: номер, сужено ли оно до одного счёта и сколько записей снимет отзыв."""
    if not rules or not await auto_journal.ready(s):
        return {}
    rows = (await s.execute(text("SELECT id, narrowed FROM fin_explain_rules WHERE id IN :ids").bindparams(
        bindparam("ids", expanding=True)), {"ids": sorted(int(r.partition(":")[2]) for r in rules)})).all()
    count = dict((await s.execute(text(
        "SELECT rule, count(*) FROM fin_explanations WHERE rule IN :rules AND explained_by = :by AND NOT edited_by_owner"
        " GROUP BY rule").bindparams(bindparam("rules", expanding=True)),
        {"rules": sorted(rules), "by": auto_journal.BY_RULE})).tuples().all())
    return {(key := f"owner_rule:{r.id}"): {"id": r.id, "narrowed": bool(r.narrowed), "count": count.get(key, 0)}
            for r in rows}


async def explanation_of(tx_id: int) -> dict | None:
    """Служебное чтение одной записи без проверки контура — для тестов и записи; показ идёт через `visible_explanations`."""
    async with get_session() as s:
        row = (await s.execute(text(
            "SELECT status, explanation, explained_by, rule, confidence, linked_tx_id FROM fin_explanations WHERE tx_id = :t"),
            {"t": tx_id})).first()
    return dict(row._mapping) if row else None


async def visible_explanations(tx_ids: list[int], refs: set[str]) -> dict[int, dict]:
    """Объяснения для показа: счёт операции перепроверяется по текущему контуру при каждом чтении.

    Снят счёт или ключ — объяснение пропадает из показа (строка в таблице остаётся и вернётся вместе со счётом);
    связанная операция вне контура не раскрывается.
    """
    if not tx_ids or not refs:
        return {}
    async with get_session() as s:
        available = await storage_available(s)
        fields = ", ".join(f"{explanation_field(k, available)} AS {k}"
                           for k in ("status", "explanation", "explained_by", "confidence"))
        details = "e.rule, e.linked_tx_id" if available else "NULL AS rule, NULL AS linked_tx_id"
        present = "e.tx_id IS NOT NULL OR " if available else ""
        stmt = text(
            f"SELECT t.id AS tx_id, {fields}, {details} FROM fin_transactions t"
            f" JOIN fin_accounts a ON a.id = t.account_id{explanation_join(available)}"
            f" WHERE t.id IN :ids AND a.provider_ref IN :refs AND ({present}({OWNER_ANSWER}))"
        ).bindparams(bindparam("ids", expanding=True), bindparam("refs", expanding=True))
        rows = (await s.execute(stmt, {"ids": tx_ids, "refs": sorted(refs)})).all()
        linked = {r.linked_tx_id for r in rows if r.linked_tx_id}
        inside = set()
        if linked:
            inside = set((await s.execute(text(
                "SELECT t.id FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
                " WHERE t.id IN :ids AND a.provider_ref IN :refs"
            ).bindparams(bindparam("ids", expanding=True), bindparam("refs", expanding=True)),
                {"ids": sorted(linked), "refs": sorted(refs)})).scalars())
    return {r.tx_id: {**{k: v for k, v in r._mapping.items() if k != "tx_id"},
                      "linked_tx_id": r.linked_tx_id if r.linked_tx_id in inside else None} for r in rows}


async def owner_answer(tx_id: int) -> dict | None:
    """Ручной ответ владельца в самой операции (лента F6)."""
    async with get_session() as s:
        row = (await s.execute(text(
            f"SELECT t.status, t.explanation, t.explained_by FROM fin_transactions t WHERE t.id = :t AND {OWNER_ANSWER}"),
            {"t": tx_id})).first()
    return {**row._mapping, "rule": None} if row else None
