"""Привязка чеков и подтверждений оплаты к операциям Финансов (часть D3, шаг 1, без vision).

Чек — сумма с валютой в `event_money` (письмо, вложение, чат), операция — проводка
`fin_postings`. Совпадение по сумме и валюте обязательно; дальше вклад даёт близость по
времени, источник суммы (вложение или распознанный документ надёжнее упоминания в тексте) и
слова контрагента. Уверенное совпадение — запись `fin_tx_links` с `decided_by='d3:auto'`.
Сомнительное только предлагается: запись `d3:review` и показ в списке разбора, без
автослияния. Решение владельца (`decide_review`) сильнее автомата и не перезаписывается.

Выключено по умолчанию: запись только при `D3_RECEIPTS=on`; пробный прогон флага не требует.
Откат — `rollback`: удаляет только собственные записи (`d3:*`), данные и решения владельца
не трогает. Миграции нет: таблица `fin_tx_links` создана в 094.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.events.visibility import not_hidden_sql
from vera_shared.timeutil import utc_naive_now

AUTO, REVIEW = "d3:auto", "d3:review"
OWNER, OWNER_REJECTED = "owner", "owner:rejected"
KIND_RECEIPT, KIND_CANDIDATE, KIND_REJECTED = "receipt", "receipt_candidate", "receipt_rejected"

WINDOW_DAYS = 3
AUTO_MIN = 0.8        # уверенно: автосвязь
REVIEW_MIN = 0.55     # сомнительно: в список разбора
AUTO_GAP = 0.15       # у лучшего должен быть запас над вторым, иначе только разбор
REVIEW_PER_TX = 3
STRONG_ORIGINS = ("attachment", "media")
_WEIGHTS = {"base": 0.4, "date": 0.25, "counterparty": 0.2}
_ORIGIN_SCORE = {"attachment": 0.15, "media": 0.15, "text": 0.05}
_NOISE = frozenset({"payment", "transfer", "card", "purchase", "online", "visa", "mastercard", "ltd",
                    "llc", "inc", "company", "перевод", "оплата", "покупка", "карта", "from", "to"})


def enabled() -> bool:
    """Запись связей включается явно: `D3_RECEIPTS=on`."""
    return os.environ.get("D3_RECEIPTS", "off").strip().lower() == "on"


@dataclass(frozen=True)
class Tx:
    id: int
    at: datetime            # UTC без tzinfo
    amount: Decimal
    currency: str
    counterparty: str = ""


@dataclass(frozen=True)
class Cand:
    event_id: int
    occurred_at: datetime
    origin: str
    source: str = ""
    text: str = ""


@dataclass
class Decision:
    tx_id: int
    auto: tuple[Cand, float] | None = None
    review: list[tuple[Cand, float]] = field(default_factory=list)


def _tokens(raw: str) -> list[str]:
    return [w for w in re.findall(r"[^\W\d_]{3,}", raw.casefold()) if w not in _NOISE]


def score(tx: Tx, cand: Cand, window_days: int = WINDOW_DAYS) -> float | None:
    """Оценка 0..1 или None, если сумма/валюта/окно времени не сходятся."""
    days = abs((cand.occurred_at - tx.at).total_seconds()) / 86400
    if days > window_days:
        return None
    haystack = cand.text.casefold()
    names = _tokens(tx.counterparty)
    counterparty = bool(names) and any(t in haystack for t in names)
    value = (_WEIGHTS["base"] + _WEIGHTS["date"] * max(0.0, 1 - days / (window_days + 1))
             + _ORIGIN_SCORE.get(cand.origin, 0.0) + _WEIGHTS["counterparty"] * counterparty)
    return round(min(value, 1.0), 3)


def decide(tx: Tx, cands: list[Cand], window_days: int = WINDOW_DAYS) -> Decision:
    """Лучший кандидат автосвязывается только при высокой оценке, сильном источнике суммы и
    явном отрыве от второго; всё остальное выше порога идёт в разбор."""
    scored = sorted(((c, s) for c in cands if (s := score(tx, c, window_days)) is not None),
                    key=lambda p: (-p[1], p[0].event_id))
    out = Decision(tx.id)
    if not scored:
        return out
    best, best_score = scored[0]
    runner_up = scored[1][1] if len(scored) > 1 else 0.0
    if best_score >= AUTO_MIN and best.origin in STRONG_ORIGINS and best_score - runner_up >= AUTO_GAP:
        out.auto = (best, best_score)
        return out
    out.review = [(c, s) for c, s in scored if s >= REVIEW_MIN][:REVIEW_PER_TX]
    return out


@dataclass
class Report:
    apply: bool
    transactions: int = 0
    with_candidates: int = 0
    auto: int = 0
    review: int = 0
    written: int = 0


_TX_PAGE = text(
    "SELECT t.id, (t.at AT TIME ZONE 'UTC') AS at, t.amount, t.currency, "
    "COALESCE(t.counterparty_raw, '') || ' ' || COALESCE(t.description, '') AS who "
    "FROM fin_postings t WHERE t.id > :after AND t.at >= :start AND t.currency IS NOT NULL "
    "AND NOT EXISTS (SELECT 1 FROM fin_tx_links l WHERE l.tx_id = t.id "
    "AND (l.decided_by LIKE 'owner%' OR l.decided_by = :auto)) ORDER BY t.id LIMIT :lim")
_CANDS = text(
    "SELECT t.id AS tx_id, m.event_id, m.occurred_at, m.origin, e.source, "
    "left(e.content_text, 4000) AS body FROM fin_postings t "
    "JOIN event_money m ON m.amount = abs(t.amount) AND upper(m.currency) = upper(t.currency) "
    "AND m.occurred_at BETWEEN (t.at AT TIME ZONE 'UTC') - make_interval(days => :w) "
    "AND (t.at AT TIME ZONE 'UTC') + make_interval(days => :w) "
    f"JOIN events e ON e.id = m.event_id AND {not_hidden_sql('e')} "
    "WHERE t.id = ANY(:ids)")
_PUT = text(
    "INSERT INTO fin_tx_links (tx_id, event_id, kind, confidence, decided_by) "
    "VALUES (:tx, :ev, :kind, :conf, :by) ON CONFLICT (tx_id, event_id) DO NOTHING")
_DROP_REVIEW = text("DELETE FROM fin_tx_links WHERE tx_id = :tx AND decided_by = :by")


async def run(s: AsyncSession, apply: bool, months: int = 12, window_days: int = WINDOW_DAYS,
              batch: int = 200, limit: int | None = None) -> Report:
    """Один проход по проводкам без решения. `apply` без флага `D3_RECEIPTS=on` запрещён."""
    if apply and not enabled():
        raise PermissionError("D3_RECEIPTS не включён: запись связей выключена")
    report, after = Report(apply=apply), 0
    start = utc_naive_now() - timedelta(days=30 * months)
    while limit is None or report.transactions < limit:
        size = batch if limit is None else min(batch, limit - report.transactions)
        txs = (await s.execute(_TX_PAGE, {"after": after, "start": start, "auto": AUTO,
                                          "lim": size})).all()
        if not txs:
            break
        by_id = {r[0]: Tx(r[0], r[1], Decimal(r[2]), r[3], r[4]) for r in txs}
        cands: dict[int, list[Cand]] = {i: [] for i in by_id}
        for r in (await s.execute(_CANDS, {"ids": list(by_id), "w": window_days})).all():
            cands[r[0]].append(Cand(r[1], r[2], r[3], r[4], r[5]))
        for tx_id, tx in by_id.items():
            report.transactions += 1
            after = max(after, tx_id)
            d = decide(tx, cands[tx_id], window_days)
            if d.auto:
                report.with_candidates += 1
                report.auto += 1
                if apply:
                    await s.execute(_DROP_REVIEW, {"tx": tx_id, "by": REVIEW})
                    res = await s.execute(_PUT, {"tx": tx_id, "ev": d.auto[0].event_id,
                                                 "kind": KIND_RECEIPT, "conf": d.auto[1], "by": AUTO})
                    report.written += res.rowcount or 0
            elif d.review:
                report.with_candidates += 1
                report.review += len(d.review)
                if apply:
                    for cand, sc in d.review:
                        res = await s.execute(_PUT, {"tx": tx_id, "ev": cand.event_id,
                                                     "kind": KIND_CANDIDATE, "conf": sc, "by": REVIEW})
                        report.written += res.rowcount or 0
        if apply:
            await s.commit()
    return report


_REVIEW_LIST = text(
    "SELECT l.tx_id, l.event_id, l.confidence, t.at, t.amount, t.currency, t.counterparty_raw, "
    "e.source, m.origin, m.excerpt FROM fin_tx_links l JOIN fin_transactions t ON t.id = l.tx_id "
    "JOIN events e ON e.id = l.event_id LEFT JOIN event_money m ON m.event_id = l.event_id "
    "AND m.amount = abs(t.amount) AND upper(m.currency) = upper(t.currency) "
    "WHERE l.decided_by = :by ORDER BY l.confidence DESC, l.tx_id LIMIT :lim")
_UNMATCHED = text(
    "SELECT m.event_id, m.amount, m.currency, m.origin, m.occurred_at, m.excerpt FROM event_money m "
    "WHERE m.origin IN ('attachment', 'media') AND m.occurred_at >= :start "
    "AND NOT EXISTS (SELECT 1 FROM fin_tx_links l WHERE l.event_id = m.event_id "
    "AND l.kind = 'receipt') ORDER BY m.occurred_at DESC LIMIT :lim")


async def review_list(s: AsyncSession, limit: int = 100) -> list[dict]:
    """Сомнительные пары «операция — событие» с уровнем уверенности для показа владельцу."""
    rows = (await s.execute(_REVIEW_LIST, {"by": REVIEW, "lim": limit})).mappings().all()
    return [dict(r) for r in rows]


async def unmatched_receipts(s: AsyncSession, months: int = 12, limit: int = 100) -> list[dict]:
    """Чеки из вложений и документов без операции — «нет операции» (метка не пишется в базу)."""
    start = utc_naive_now() - timedelta(days=30 * months)
    rows = (await s.execute(_UNMATCHED, {"start": start, "lim": limit})).mappings().all()
    return [dict(r) for r in rows]


async def decide_review(s: AsyncSession, tx_id: int, event_id: int, accept: bool) -> bool:
    """Решение владельца по предложенной паре. Принять — связь `receipt` от `owner`, остальные
    предложения по операции снимаются; отклонить — пара помнится как `receipt_rejected`."""
    kind, by = (KIND_RECEIPT, OWNER) if accept else (KIND_REJECTED, OWNER_REJECTED)
    res = await s.execute(text(
        "UPDATE fin_tx_links SET kind = :kind, decided_by = :by WHERE tx_id = :tx AND event_id = :ev "
        "AND decided_by = :review"), {"kind": kind, "by": by, "tx": tx_id, "ev": event_id,
                                      "review": REVIEW})
    if res.rowcount and accept:
        await s.execute(_DROP_REVIEW, {"tx": tx_id, "by": REVIEW})
    await s.commit()
    return bool(res.rowcount)


async def rollback(s: AsyncSession) -> int:
    """Снять только то, что поставил автомат (`d3:auto`, `d3:review`); решения владельца остаются."""
    res = await s.execute(text("DELETE FROM fin_tx_links WHERE decided_by IN (:a, :r)"),
                          {"a": AUTO, "r": REVIEW})
    await s.commit()
    return res.rowcount or 0
