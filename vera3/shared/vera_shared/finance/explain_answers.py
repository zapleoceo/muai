"""Ответы владельца: запись правила из ответа (версия, замена, история) и ручное объяснение операции."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import text

from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal
from vera_shared.finance.auto_journal import row_lock
from vera_shared.finance.explain_owner_rules import _TIMES, _kinds, _learning
from vera_shared.finance.explain_questions import PATTERN_MAX, for_next
from vera_shared.finance.explain_rules import recipient
from vera_shared.timeutil import utc_naive_now


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def rule_key(name: str, account_id: int, direction: str | None, currency: str | None, op_type: str | None = None) -> str:
    """Без вида операции ключ прежний: правила, записанные до миграции 133, его не меняют."""
    parts = [name, account_id, direction, currency, *([op_type] if op_type else [])]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


async def add_rule(pattern: str, explanation: str, direction: str | None = None, currency: str | None = None, *,
                   account_id: int | None = None, source_ref: str | None = None,
                   answered_at: datetime | None = None) -> int | None:
    """Единственная запись правила владельца.

    Без `source_ref` — прежнее правило по подстроке. С `source_ref` — правило из ответа владельца (миграция 128):
    получатель `pattern` целиком на счёте `account_id`, ссылка на ответ, его дата и версия. Действует последний по
    дате ответ: более поздний с другим текстом заменяет действующее правило (оно остаётся в истории), более ранний
    или данный до отзыва ложится в историю сразу. Повтор действующего ответа тоже ложится в историю: так каждый ответ
    записан один раз и заново не читается. Возвращает номер записанной строки или None: ответ уже записан, повторяет
    действующее правило, запись проиграла параллельной или хранилище без 128. Вида операции такая запись не знает, его хранит `add_answer`.
    """
    if source_ref is None:
        async with get_session() as s:
            ident = await s.scalar(text(
                "INSERT INTO fin_explain_rules (pattern, explanation, direction, currency)"
                " VALUES (:p, :e, :d, :c) RETURNING id"),
                {"p": pattern.strip(), "e": explanation, "d": direction, "c": currency})
            await s.commit()
        return ident
    name, words = recipient(pattern), " ".join(explanation.split())
    if not name or len(name) > PATTERN_MAX or account_id is None or answered_at is None or not words:
        raise ValueError("правилу из ответа нужны точный получатель, счёт, дата и текст ответа")
    async with get_session() as s:
        if not await _learning(s):
            return None
        ident = await _add_answer(s, name, words, direction, currency, account_id, source_ref, _naive(answered_at))
        await s.commit()
    return ident


async def add_answer(s, tx, explanation: str, answered_at: datetime) -> bool:
    """Владелец выбрал «и для следующих таких же»: правило пишется в транзакции самого ответа и действует
    только на операции того же вида. False — правила не бывает или вид хранить негде (нет миграции 133)."""
    if for_next(tx.op_type, tx.counterparty_raw) is None or not tx.amount:
        return False
    if not await _learning(s) or not await _kinds(s):
        return False
    await _add_answer(s, recipient(tx.counterparty_raw), explanation, "in" if tx.amount > 0 else "out", tx.currency,
                      tx.account_id, f"tx:{tx.id}@{answered_at.isoformat()}", answered_at, tx.op_type)
    return True


async def _add_answer(s, name: str, words: str, direction: str | None, currency: str | None, account_id: int,
                      source_ref: str, answered_at: datetime, op_type: str | None = None) -> int | None:
    # Прежнее правило того же получателя без вида операции новый ответ заменяет: иначе оно ожило бы после отзыва нового.
    key, before = rule_key(name, account_id, direction, currency, op_type), rule_key(name, account_id, direction, currency)
    if await s.scalar(text("SELECT id FROM fin_explain_rules WHERE source_ref = :r"), {"r": source_ref}):
        return None
    lock = " FOR UPDATE" if s.bind.dialect.name == "postgresql" else ""
    auto = await auto_journal.ready(s)
    rows = (await s.execute(text(
        f"SELECT id, explanation, archived, version, answered_at, revoked_at, rule_key{', narrowed' if auto else ''}"
        " FROM fin_explain_rules"
        f" WHERE rule_key IN (:k, :before) ORDER BY id{lock}").columns(**_TIMES), {"k": key, "before": before})).all()
    acting = [r for r in rows if not r.archived]
    live = next((r for r in acting if r.rule_key == key), None)
    repeated = live is not None and " ".join(live.explanation.split()) == words
    moments = [at for r in rows for at in (r.answered_at, r.revoked_at) if at is not None]
    acts = not repeated and (not moments or answered_at > max(moments))
    replaced = acting if acts else []
    for row in replaced:
        await s.execute(text("UPDATE fin_explain_rules SET archived = true WHERE id = :i"), {"i": row.id})
    more = {"op_type": op_type} if op_type else {}
    if auto:  # решение «только для счёта ответа» новая версия сохраняет, и после отзыва тоже
        gone = [r for r in rows if r.rule_key == key and r.revoked_at]
        last = live or max(gone, key=lambda r: r.revoked_at, default=None)
        more.update(auto_from=utc_naive_now(), narrowed=bool(last and last.narrowed))
    names, values = ("".join(f", {mark}{name}" for name in more) for mark in ("", ":"))
    ident = await s.scalar(text(
        "INSERT INTO fin_explain_rules (pattern, explanation, direction, currency, archived, created_at, exact,"
        f" account_id, rule_key, version, source_ref, answered_at, superseded_by{names})"
        f" VALUES (:p, :e, :d, :c, :old, :now, true, :acc, :k, :v, :r, :at, :by{values}) ON CONFLICT DO NOTHING RETURNING id"),
        {"p": name, "e": words, "d": direction, "c": currency, "old": not acts, "now": utc_naive_now(),
         "acc": account_id, "k": key, "v": max([int(r.version or 0) for r in rows] or [0]) + 1, "r": source_ref,
         "at": answered_at, "by": None if acts or not acting else (live or acting[0]).id, **more})
    # None: параллельная запись о том же получателе. Действующее правило держит `lock`, поэтому здесь его ещё не было
    for row in replaced if ident is not None else ():
        await s.execute(text("UPDATE fin_explain_rules SET superseded_by = :n WHERE id = :i"), {"n": ident, "i": row.id})
    return None if repeated else ident


async def owner_edit(tx_id: int, explanation: str) -> None:
    """Ручное объяснение владельца: заменяет автоматическое и больше не откатывается откатом прохода."""
    async with get_session() as s:
        if lock := row_lock(s):  # правка готовой строки объяснения сама операцию не блокирует
            await s.execute(text(f"SELECT id FROM fin_transactions WHERE id = :t{lock}"), {"t": tx_id})
        await s.execute(text(
            "INSERT INTO fin_explanations (tx_id, status, explanation, explained_by, confidence, edited_by_owner)"
            " VALUES (:t, 'explained', :e, 'owner', 1, true)"
            " ON CONFLICT (tx_id) DO UPDATE SET status = 'explained', explanation = EXCLUDED.explanation,"
            " explained_by = 'owner', rule = NULL, linked_tx_id = NULL, confidence = 1, run_id = NULL, edited_by_owner = true,"
            " explained_at = :at"), {"t": tx_id, "e": explanation, "at": utc_naive_now()})
        await s.commit()
