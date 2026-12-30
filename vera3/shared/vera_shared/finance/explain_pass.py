"""Проход правил по личному контуру (F5): что записать об операции и запись по правилам. fin_transactions не пишется."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import DateTime, bindparam, text

from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal
from vera_shared.finance.explain_owner_rules import revoked, rules
from vera_shared.finance.explain_rules import (
    Explained,
    OwnerRule,
    Tx,
    explain,
)
from vera_shared.finance.explain_view import OWNER_ANSWER
from vera_shared.finance.explain_write import _save
from vera_shared.finance.scope import POSTING_KINDS

LOOKBACK_LIMIT = 500
RefsProvider = Callable[[], Awaitable[set[str]]]


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _tx(r) -> Tx:
    return Tx(r.id, r.account_id, _aware(r.at), Decimal(str(r.amount)), r.currency, r.counterparty_raw, r.description,
              r.op_type)


def _applies(rule: OwnerRule) -> bool:
    """Само пишется правило, у которого записан вид операции: такие появляются из ответа владельца с миграции 133.
    Дата операции не важна: ответ относится и к прошлым таким же. Прежние правила без вида не записываются."""
    return rule.op_type is not None and rule.answered_at is not None and rule.auto_from is not None


def _decide(tx: Tx, others: list[Tx], owner_rules: list[OwnerRule], confirmed: frozenset[frozenset[int]],
            auto: bool, refused: set[int], revoked: list[OwnerRule], answers_only: bool = False) -> Explained | None:
    """Что записать об операции. Правило из ответа — только при журнале 139 и без отказа владельца; иначе ничего:
    более слабое правило по подстроке такую операцию тоже не объясняет."""
    found = explain(tx, others, owner_rules, confirmed, revoked, refused)
    learned = {f"owner_rule:{r.id}": r for r in owner_rules if r.source_ref}
    if found is None or found.rule not in learned:
        return None if answers_only else found
    if not auto or not _applies(learned[found.rule]) or tx.id in refused:
        return None
    return Explained(found.explanation, auto_journal.BY_RULE, 1.0, found.rule)


_COLS = "t.id, t.account_id, t.at, t.amount, t.currency, t.counterparty_raw, t.description, t.op_type"
_KINDS = ", ".join(f"'{k}'" for k in POSTING_KINDS)
_BASE = ("FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id WHERE a.provider_ref IN :refs"
         f" AND t.op_type IN ({_KINDS})")


_TODO = (f"NOT COALESCE(({OWNER_ANSWER}), false)"
         " AND NOT EXISTS (SELECT 1 FROM fin_explanations e WHERE e.tx_id = t.id)")


async def run_rules(refs: RefsProvider, limit: int = 100, confirmed: frozenset[frozenset[int]] = frozenset(),
                    run_id: str | None = None, *, answers_only: bool = False) -> int:
    """Правила по ещё не объяснённым проводкам личного контура. Возвращает число новых объяснений.

    `run_id` — метка прохода (по умолчанию новая): `rollback(run_id)` убирает только его строки. `refs` — функция, отдающая текущий контур (`dashboard…finance.scope.confirmed_refs`): читается в начале и
    заново перед каждой записью. `confirmed` — подтверждённые пары переводов (id операций); совпадение суммы и времени без подтверждения
    объяснением не становится. Контур проверяется до вызова правил: без `refs` ничего не читается.

    Правило из ответа владельца с миграцией 139 пишется само, в том числе о прошлых операциях (решение владельца 25.12, FIN-07):
    `explained_by='owner_rule'`, строка в журнале `auto_journal`, отмена владельцем `auto_journal.undo`, отзыв правила
    снимает всё записанное по нему. Условия — `_applies` и `auto_journal.allowed`. Без 139 ничего не пишется, Финансист
    предлагает. Операции, на которые владелец ответил сам, не читаются.

    `answers_only` — писать только по правилам из ответов владельца (так проход работает при `FINANCE_EXPLAIN=off`):
    правила по подстроке и подтверждённые переводы остаются под переключателем.

    Нет подходящего правила — строки нет: такая операция идёт дальше в `/context/transaction` и очередь.
    """
    run_id = run_id or uuid4().hex
    start = await refs()
    if not start:
        return 0
    owner_rules = await rules()
    if not owner_rules and not confirmed:
        return 0
    gone = await revoked()  # после действующих: отзыв между чтениями виден хотя бы в одном из них
    async with get_session() as s:
        columns = {"at": DateTime(timezone=True)}
        todo = (await s.execute(
            text(f"SELECT {_COLS} {_BASE} AND {_TODO}"
                 " ORDER BY t.at DESC LIMIT :limit").columns(**columns).bindparams(bindparam("refs", expanding=True)),
            {"refs": sorted(start), "limit": limit})).all()
        pool = (await s.execute(
            text(f"SELECT {_COLS} {_BASE} ORDER BY t.at DESC LIMIT :cap").columns(**columns)
            .bindparams(bindparam("refs", expanding=True)), {"refs": sorted(start), "cap": LOOKBACK_LIMIT})).all()
        auto = await auto_journal.ready(s)
        refused = await auto_journal.refused(s, [r.id for r in todo]) if auto else set()
    others = [_tx(r) for r in pool]
    created = 0
    for row in todo:
        found = _decide(_tx(row), others, owner_rules, confirmed, auto, refused, gone, answers_only)
        if found and await _save(row.id, found, await refs(), run_id):  # контур перечитывается перед каждой записью
            created += 1
    return created


async def apply_rules_to(tx_id: int, refs: set[str], run_id: str | None = None) -> bool:
    """То же решение, что у `run_rules`, для одной операции при её разборе Финансистом: правило из ответа владельца
    записывается сразу, без вопроса и предложения. Переводы здесь не объясняются. True — запись создана."""
    if not refs:
        return False
    owner_rules = [r for r in await rules() if r.source_ref]
    if not owner_rules:
        return False
    gone = await revoked()
    async with get_session() as s:
        if not await auto_journal.ready(s):
            return False
        row = (await s.execute(
            text(f"SELECT {_COLS} {_BASE} AND t.id = :t AND {_TODO}")
            .columns(at=DateTime(timezone=True)).bindparams(bindparam("refs", expanding=True)),
            {"refs": sorted(refs), "t": tx_id})).first()
        if row is None:
            return False
        refused = await auto_journal.refused(s, [tx_id])
    found = _decide(_tx(row), [], owner_rules, frozenset(), True, refused, gone)
    return found is not None and await _save(tx_id, found, refs, run_id or uuid4().hex)
