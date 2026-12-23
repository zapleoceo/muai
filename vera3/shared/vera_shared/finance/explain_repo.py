"""Объяснения операций (миграция 106) и проход правил по личному контуру. fin_transactions не пишется."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import DateTime, bindparam, text

from vera_shared.db.engine import get_session
from vera_shared.finance.explain_rules import Explained, OwnerRule, Tx, explain
from vera_shared.finance.scope import POSTING_KINDS
from vera_shared.timeutil import utc_naive_now

LOOKBACK_LIMIT = 500
RefsProvider = Callable[[], Awaitable[set[str]]]
OWNER_ANSWER = "t.status = 'explained' AND t.explained_by = 'owner'"


def enabled() -> bool:
    value = os.getenv("FINANCE_EXPLAIN", "off").strip().lower() or "off"
    if value not in ("off", "on"):
        raise ValueError(f"FINANCE_EXPLAIN={value!r}: ожидается off или on")
    return value == "on"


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


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _tx(r) -> Tx:
    return Tx(r.id, r.account_id, _aware(r.at), Decimal(str(r.amount)), r.currency, r.counterparty_raw, r.description)


async def rules() -> list[OwnerRule]:
    async with get_session() as s:
        rows = (await s.execute(text(
            "SELECT id, pattern, explanation, direction, currency FROM fin_explain_rules WHERE NOT archived"))).all()
    return [OwnerRule(r.id, r.pattern, r.explanation, r.direction, r.currency) for r in rows]


async def add_rule(pattern: str, explanation: str, direction: str | None = None, currency: str | None = None) -> int:
    async with get_session() as s:
        ident = await s.scalar(text(
            "INSERT INTO fin_explain_rules (pattern, explanation, direction, currency)"
            " VALUES (:p, :e, :d, :c) RETURNING id"), {"p": pattern.strip(), "e": explanation, "d": direction, "c": currency})
        await s.commit()
    return ident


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


def _live(alias: str, dialect: str) -> str:
    """Живой контур прямо в SQL вставки: счёт должен быть в нём именно сейчас, а не в переданном ранее наборе.

    Mono — ключ есть в `accounts` документа finance_mono/self; Bybit — это текущий ключ (`bybit:<область>` самого
    свежего документа finance_bybit, как `fin_bybit_ref`). Те же источники, что у `finance.scope.confirmed_refs`.
    """
    pg = dialect == "postgresql"
    mono = ("EXISTS (SELECT 1 FROM console_studio_items c WHERE c.kind = 'finance_mono' AND c.id = 'self'"
            + (f" AND jsonb_exists(c.body->'accounts', substr({alias}.provider_ref, 6)))" if pg else
               f" AND json_extract(c.body, '$.accounts.' || substr({alias}.provider_ref, 6)) IS NOT NULL)"))
    last = "c.body->>'last_sync'" if pg else "json_extract(c.body, '$.last_sync')"
    bybit = (f"{alias}.provider_ref = (SELECT 'bybit:' || c.id FROM console_studio_items c"
             f" WHERE c.kind = 'finance_bybit' AND c.id NOT LIKE '%/%' ORDER BY {last} DESC LIMIT 1)")
    return f"(({alias}.provider_ref LIKE 'mono:%' AND {mono}) OR ({alias}.provider_ref LIKE 'bybit:%' AND {bybit}))"


LOCK_SCOPE = (
    "SELECT 1 FROM console_studio_items WHERE (kind = 'finance_mono' AND id = 'self')"
    " OR (kind = 'finance_bybit' AND id NOT LIKE '%/%') ORDER BY kind, id FOR SHARE"
)


async def _insert(s, tx_id: int, found: Explained, refs: set[str], run_id: str | None) -> bool:
    dialect = s.bind.dialect.name
    if dialect == "postgresql":
        # Строки контура берутся FOR SHARE до вставки: отзыв (UPDATE/DELETE документа) ждёт нашего коммита, а сама
        # вставка видит самое свежее закоммиченное состояние — окна READ COMMITTED между проверкой и записью нет.
        await s.execute(text(LOCK_SCOPE))
    stmt = text(
        "INSERT INTO fin_explanations (tx_id, status, explanation, explained_by, rule, confidence, linked_tx_id, run_id)"
        " SELECT t.id, 'explained', :e, :by, :r, :c, :l, :run FROM fin_transactions t"
        " JOIN fin_accounts a ON a.id = t.account_id"
        f" WHERE t.id = :t AND a.provider_ref IN :refs AND {_live('a', dialect)}"
        " AND (CAST(:l AS BIGINT) IS NULL OR EXISTS (SELECT 1 FROM fin_transactions lt JOIN fin_accounts la"
        f" ON la.id = lt.account_id WHERE lt.id = :l AND la.provider_ref IN :refs AND {_live('la', dialect)}))"
        " ON CONFLICT (tx_id) DO NOTHING"
    ).bindparams(bindparam("refs", expanding=True))
    result = await s.execute(stmt, {"t": tx_id, "e": found.explanation, "by": found.explained_by, "r": found.rule,
                                    "c": found.confidence, "l": found.linked_tx_id, "run": run_id,
                                    "refs": sorted(refs)})
    return bool(result.rowcount)  # записана ровно одна строка или ни одной


async def _save(tx_id: int, found: Explained, refs: set[str], run_id: str | None = None, session=None) -> bool:
    """Первое объяснение остаётся: повтор прохода ничего не меняет. True — запись создана.

    Контур проверяется в самой вставке двумя способами: счёт в переданном `refs` и в живом источнике контура
    (`_live`) — отзыв между чтением и записью объяснения не оставляет. То же для связанной операции.
    """
    if not refs:
        return False
    if session is not None:  # вызывающий держит транзакцию (тест блокировки); коммит за ним
        return await _insert(session, tx_id, found, refs, run_id)
    async with get_session() as s:
        written = await _insert(s, tx_id, found, refs, run_id)
        await s.commit()
    return written


async def run_rules(refs: RefsProvider, limit: int = 100, confirmed: frozenset[frozenset[int]] = frozenset(),
                    run_id: str | None = None) -> int:
    """Правила по ещё не объяснённым проводкам личного контура. Возвращает число новых объяснений.

    `run_id` — метка прохода (по умолчанию новая): `rollback(run_id)` убирает только его строки. `refs` — функция, отдающая текущий контур (`dashboard…finance.scope.confirmed_refs`): читается в начале и
    заново перед каждой записью. `confirmed` — подтверждённые пары переводов (id операций); совпадение суммы и времени без подтверждения
    объяснением не становится. Контур проверяется до вызова правил: без `refs` ничего не читается.

    Нет подходящего правила — строки нет: такая операция идёт дальше в `/context/transaction` и очередь.
    """
    run_id = run_id or uuid4().hex
    start = await refs()
    if not start:
        return 0
    owner_rules = await rules()
    if not owner_rules and not confirmed:
        return 0
    kinds = ", ".join(f"'{k}'" for k in POSTING_KINDS)
    cols = "t.id, t.account_id, t.at, t.amount, t.currency, t.counterparty_raw, t.description"
    base = (f"FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
            f" WHERE a.provider_ref IN :refs AND t.op_type IN ({kinds})")
    async with get_session() as s:
        columns = {"at": DateTime(timezone=True)}
        todo = (await s.execute(
            text(f"SELECT {cols} {base} AND NOT EXISTS (SELECT 1 FROM fin_explanations e WHERE e.tx_id = t.id)"
                 " ORDER BY t.at DESC LIMIT :limit").columns(**columns).bindparams(bindparam("refs", expanding=True)),
            {"refs": sorted(start), "limit": limit})).all()
        pool = (await s.execute(
            text(f"SELECT {cols} {base} ORDER BY t.at DESC LIMIT :cap").columns(**columns)
            .bindparams(bindparam("refs", expanding=True)), {"refs": sorted(start), "cap": LOOKBACK_LIMIT})).all()
    others = [_tx(r) for r in pool]
    created = 0
    for row in todo:
        found = explain(_tx(row), others, owner_rules, confirmed)
        if found and await _save(row.id, found, await refs(), run_id):  # контур перечитывается перед каждой записью
            created += 1
    return created


async def owner_edit(tx_id: int, explanation: str) -> None:
    """Ручное объяснение владельца: заменяет автоматическое и больше не откатывается откатом прохода."""
    async with get_session() as s:
        await s.execute(text(
            "INSERT INTO fin_explanations (tx_id, status, explanation, explained_by, confidence, edited_by_owner)"
            " VALUES (:t, 'explained', :e, 'owner', 1, true)"
            " ON CONFLICT (tx_id) DO UPDATE SET status = 'explained', explanation = EXCLUDED.explanation,"
            " explained_by = 'owner', rule = NULL, linked_tx_id = NULL, confidence = 1, run_id = NULL, edited_by_owner = true,"
            " explained_at = :at"), {"t": tx_id, "e": explanation, "at": utc_naive_now()})
        await s.commit()


async def rollback(run_id: str) -> int:
    """Откат прохода: убирает только строки этого `run_id`, которые владелец не правил руками.

    Правила владельца, ручные объяснения, строки других проходов и `fin_*` остаются.
    """
    if not run_id:
        raise ValueError("run_id обязателен: откат всех объяснений не поддерживается")
    async with get_session() as s:
        result = await s.execute(text("DELETE FROM fin_explanations WHERE run_id = :r AND NOT edited_by_owner"),
                                 {"r": run_id})
        await s.commit()
    return result.rowcount or 0


async def owner_answer(tx_id: int) -> dict | None:
    """Ручной ответ владельца в самой операции (лента F6)."""
    async with get_session() as s:
        row = (await s.execute(text(
            f"SELECT t.status, t.explanation, t.explained_by FROM fin_transactions t WHERE t.id = :t AND {OWNER_ANSWER}"),
            {"t": tx_id})).first()
    return {**row._mapping, "rule": None} if row else None
