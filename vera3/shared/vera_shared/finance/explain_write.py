"""Запись объяснений в живом контуре, объяснение кодом и отмена: журнал `auto_journal`, откат прохода. fin_transactions не пишется."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy import bindparam, text

from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal, explain_answers
from vera_shared.finance.explain_rules import TO_SELF, Explained
from vera_shared.finance.explain_view import storage_available
from vera_shared.finance.scope import (
    MONO_STORE,
    OWNER_DOC,
    OWNER_FIELD,
)
from vera_shared.timeutil import utc_naive_now


def _own_mono(alias: str, dialect: str) -> str:
    """`scope.is_own` в SQL."""
    marked = (f"{alias}.body->>'{OWNER_FIELD}'" if dialect == "postgresql"
              else f"json_extract({alias}.body, '$.{OWNER_FIELD}')")
    return f"{alias}.kind = '{MONO_STORE}' AND ({alias}.id = '{OWNER_DOC}' OR {marked} = '{OWNER_DOC}')"


def _live(alias: str, dialect: str) -> str:
    """Живой контур прямо в SQL вставки: счёт должен быть в нём именно сейчас, а не в переданном ранее наборе.

    Mono — ключ есть в `accounts` своего подключения (`scope.is_own`); Bybit — это текущий ключ (`bybit:<область>` самого
    свежего документа finance_bybit, как `fin_bybit_ref`). Те же источники, что у `finance.scope.confirmed_refs`.
    """
    pg = dialect == "postgresql"
    mono = (f"EXISTS (SELECT 1 FROM console_studio_items c WHERE {_own_mono('c', dialect)}"
            + (f" AND jsonb_exists(c.body->'accounts', substr({alias}.provider_ref, 6)))" if pg else
               f" AND json_extract(c.body, '$.accounts.' || substr({alias}.provider_ref, 6)) IS NOT NULL)"))
    last = "c.body->>'last_sync'" if pg else "json_extract(c.body, '$.last_sync')"
    bybit = (f"{alias}.provider_ref = (SELECT 'bybit:' || c.id FROM console_studio_items c"
             f" WHERE c.kind = 'finance_bybit' AND c.id NOT LIKE '%/%' ORDER BY {last} DESC LIMIT 1)")
    return f"(({alias}.provider_ref LIKE 'mono:%' AND {mono}) OR ({alias}.provider_ref LIKE 'bybit:%' AND {bybit}))"


LOCK_SCOPE = (
    "SELECT 1 FROM console_studio_items c WHERE c.kind = 'finance_mono'"
    " OR (c.kind = 'finance_bybit' AND c.id NOT LIKE '%/%') ORDER BY c.kind, c.id FOR SHARE"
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


async def _write(s, tx_id: int, found: Explained, refs: set[str], run_id: str | None) -> bool:
    """Запись правила из ответа: правило, отмена и отказ владельца перепроверяются под блокировкой в этой же транзакции."""
    by_answer = found.explained_by == auto_journal.BY_RULE
    if by_answer and not await auto_journal.allowed(s, tx_id, found.rule):
        return False
    written = await _insert(s, tx_id, found, refs, run_id)
    if written and by_answer:
        await auto_journal.record(s, tx_id, found.rule, auto_journal.APPLIED, found.explanation, run_id)
    return written


async def _save(tx_id: int, found: Explained, refs: set[str], run_id: str | None = None, session=None) -> bool:
    """Первое объяснение остаётся: повтор прохода ничего не меняет. True — запись создана.

    Контур проверяется в самой вставке двумя способами: счёт в переданном `refs` и в живом источнике контура
    (`_live`) — отзыв между чтением и записью объяснения не оставляет. То же для связанной операции.
    """
    if not refs:
        return False
    if session is not None:  # вызывающий держит транзакцию (тест блокировки); коммит за ним
        return await _write(session, tx_id, found, refs, run_id)
    async with get_session() as s:
        written = await _write(s, tx_id, found, refs, run_id)
        await s.commit()
    return written


async def code_ready(tx_ids: list[int], refusal: str | None = None) -> bool:
    """Предварительная сверка `auto_journal.code_allowed` без блокировок: для выбора пути разбора."""
    async with get_session() as s:
        return await storage_available(s) and await auto_journal.code_allowed(s, tx_ids, refusal)


async def write_code(tx_ids: list[int], explanation: str, rule: str, refs: set[str], refusal: str | None = None) -> bool:
    """Код объясняет операцию сам (FIN-14): `explained_by='code'`, журнал и отмена те же, что у правил владельца.

    У перевода пишутся обе половины или ни одной. False — владелец успел решить иначе или счёт вышел из контура."""
    if not refs:
        return False
    ids, run_id = sorted(tx_ids), uuid4().hex
    async with get_session() as s:
        await auto_journal.lock_all(s, ids)
        if not await auto_journal.code_allowed(s, ids, refusal):
            return False
        for tx_id in ids:
            other = next((one for one in ids if one != tx_id), None)
            if not await _insert(s, tx_id, Explained(explanation, auto_journal.BY_CODE, 1.0, rule, other), refs, run_id):
                await s.rollback()
                return False
            await auto_journal.record(s, tx_id, rule, auto_journal.APPLIED, explanation, run_id)
        await s.commit()
    return True


KINDS = {"expense": "Расход", "income": "Доход", "transfer": TO_SELF}  # вид операции и текст без категории


def agent_text(kind: str, category: str, amount: Any) -> str:
    """Что увидит владелец. ValueError: вида нет или он спорит со знаком суммы."""
    if kind not in KINDS or (kind == "expense" and amount > 0) or (kind == "income" and amount < 0):
        raise ValueError(kind)
    words = " ".join(category.split())
    return KINDS[kind] if kind == "transfer" or not words else words


async def write_agent(s, tx: Any, kind: str, explanation: str, refs: set[str], *, remember: bool = False) -> bool:
    """Финансист записывает вид и категорию сам: `explained_by='agent'`, правило `agent:<вид>`, журнал и отмена
    те же, что у записей кода. `remember` добавляет правило для следующих операций этого получателя.

    Пишет в транзакции вызывающего: запись и итог разбора коммитятся вместе. False — операция уже объяснена,
    владелец отменял запись о ней или счёт вышел из контура; тогда не записано ничего."""
    if not refs or not (await storage_available(s) and await auto_journal.ready(s)):
        return False
    rule, run_id = f"{auto_journal.BY_AGENT}:{kind}", uuid4().hex
    await auto_journal.lock_all(s, [tx.id])
    answered = await s.scalar(text(
        "SELECT 1 FROM fin_transactions t WHERE t.id = :t AND t.status = 'explained' AND t.explained_by = 'owner'"),
        {"t": tx.id})
    if answered or await auto_journal.refused(s, [tx.id]) or not await _insert(
            s, tx.id, Explained(explanation, auto_journal.BY_AGENT, 1.0, rule), refs, run_id):
        return False
    await auto_journal.record(s, tx.id, rule, auto_journal.APPLIED, explanation, run_id)
    if remember:
        await explain_answers.add_answer(s, tx, explanation, utc_naive_now())
    return True


async def undone(tx_ids: list[int] | None = None) -> set[tuple[int, str]]:
    """Операции и правила, запись которых владелец отменил. Без списка — все. Без 139 пусто."""
    async with get_session() as s:
        return await auto_journal.undone(s, tx_ids) if await auto_journal.ready(s) else set()


async def rollback(run_id: str) -> int:
    """Откат прохода: убирает только строки этого `run_id`, которые владелец не правил руками.

    Правила владельца, ручные объяснения, строки других проходов и `fin_*` остаются. Записи по правилам из ответов
    отмечаются в журнале как отменённые: следующий проход их не повторит.
    """
    if not run_id:
        raise ValueError("run_id обязателен: откат всех объяснений не поддерживается")
    async with get_session() as s:
        gone = (await s.execute(text("DELETE FROM fin_explanations WHERE run_id = :r AND NOT edited_by_owner"
                                     " RETURNING tx_id, rule, explanation, explained_by"), {"r": run_id})).all()
        for row in gone:
            if row.explained_by in (auto_journal.BY_RULE, auto_journal.BY_CODE, auto_journal.BY_AGENT):
                await auto_journal.record(s, row.tx_id, row.rule, auto_journal.UNDONE, row.explanation, run_id)
        await s.commit()
    return len(gone)
