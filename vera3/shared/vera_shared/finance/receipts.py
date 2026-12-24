"""Привязка чеков и подтверждений оплаты к операциям Финансов (часть D3, шаг 1, без vision).

Чек — сумма с валютой в `event_money` (письмо, вложение, чат), операция — проводка
`fin_postings`. Совпадение по сумме и валюте обязательно; дальше вклад даёт близость по
времени, источник суммы (вложение или распознанный документ надёжнее упоминания в тексте) и
слова контрагента. По умолчанию любое совпадение только предлагается: запись `d3:review` и
показ в списке разбора. Автосвязь (`d3:auto`) — лишь при подтверждённом контуре счёта
(владелец `self`) И независимом идентификаторе операции, который есть с обеих сторон
(банковский идентификатор операции встречается в тексте чека), и только если чек ещё не связан
с другой операцией. Решение владельца (`decide_review`) сильнее автомата и не перезаписывается.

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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.events.visibility import not_hidden_sql
from vera_shared.projects.source_identity import veranda_mail_pattern, veranda_mail_sql
from vera_shared.timeutil import utc_naive_now

AUTO, REVIEW = "d3:auto", "d3:review"
OWNER, OWNER_REJECTED = "owner", "owner:rejected"
KIND_RECEIPT, KIND_CANDIDATE, KIND_REJECTED = "receipt", "receipt_candidate", "receipt_rejected"

WINDOW_DAYS = 3
REVIEW_MIN = 0.55     # предложение в список разбора
REVIEW_PER_TX = 3
CONFIRMED_OWNER = "self"   # подтверждённый контур счёта (fin_accounts.owner)
_ID_KEYS = ("reference", "receiptid", "invoiceid", "rrn", "transaction_id", "txid")
MIN_ID_LEN = 8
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
    ids: tuple[str, ...] = ()   # независимые идентификаторы операции из банка
    confirmed: bool = False     # счёт из подтверждённого контура


def operation_ids(raw: dict | None) -> tuple[str, ...]:
    """Банковские идентификаторы операции из полей провайдера (не хеш и не наша нумерация)."""
    out = []
    for key, value in (raw or {}).items():
        if key.lower() in _ID_KEYS and isinstance(value, str | int) and len(str(value)) >= MIN_ID_LEN:
            out.append(str(value).casefold())
    return tuple(out)


def id_matches(tx: Tx, cand: Cand) -> bool:
    haystack = cand.text.casefold()
    return any(i in haystack for i in tx.ids)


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


def decide(tx: Tx, cands: list[Cand], window_days: int = WINDOW_DAYS,
           claimed: frozenset[int] = frozenset()) -> Decision:
    """Автосвязь только для подтверждённого счёта и общего независимого идентификатора операции,
    если чек не занят другой операцией (`claimed`). Всё остальное выше порога — предложения."""
    scored = sorted(((c, s) for c in cands if (s := score(tx, c, window_days)) is not None),
                    key=lambda p: (-p[1], p[0].event_id))
    out = Decision(tx.id)
    if tx.confirmed and tx.ids:
        by_id = [(c, 1.0) for c, _ in scored if id_matches(tx, c) and c.event_id not in claimed]
        if len(by_id) == 1:
            out.auto = by_id[0]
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
    taken: int = 0     # чек уже связан с другой операцией: автосвязь заменена предложением


_TX_PAGE = text(
    "SELECT t.id, (t.at AT TIME ZONE 'UTC') AS at, t.amount, t.currency, "
    "COALESCE(t.counterparty_raw, '') || ' ' || COALESCE(t.description, '') AS who, "
    "a.owner, t.raw FROM fin_postings t JOIN fin_accounts a ON a.id = t.account_id WHERE t.id > :after AND t.at >= :start AND t.currency IS NOT NULL "
    "AND NOT EXISTS (SELECT 1 FROM fin_tx_links l WHERE l.tx_id = t.id "
    "AND (l.decided_by LIKE 'owner%' OR l.decided_by = :auto)) ORDER BY t.id LIMIT :lim")
_CANDS = text(
    "SELECT t.id AS tx_id, m.event_id, m.occurred_at, m.origin, e.source, "
    "left(e.content_text, 4000) AS body FROM fin_postings t "
    "JOIN event_money m ON m.amount = abs(t.amount) AND upper(m.currency) = upper(t.currency) "
    "AND m.occurred_at BETWEEN (t.at AT TIME ZONE 'UTC') - make_interval(days => :w) "
    "AND (t.at AT TIME ZONE 'UTC') + make_interval(days => :w) "
    f"JOIN events e ON e.id = m.event_id AND {not_hidden_sql('e')} "
    f"WHERE NOT ({veranda_mail_sql('e')}) AND t.id = ANY(:ids)")
_PUT = text(
    "INSERT INTO fin_tx_links (tx_id, event_id, kind, confidence, decided_by) "
    "VALUES (:tx, :ev, :kind, :conf, :by) ON CONFLICT (tx_id, event_id) DO NOTHING")
#: Автосвязь одним оператором: чек, уже связанный с любой операцией как `receipt`, не берётся;
#: гонку двух прогонов решает уникальный индекс (110): проигравший получает 0 строк.
_PUT_AUTO = text(
    "INSERT INTO fin_tx_links (tx_id, event_id, kind, confidence, decided_by) "
    "SELECT CAST(:tx AS BIGINT), CAST(:ev AS BIGINT), 'receipt', CAST(:conf AS REAL), "
    "CAST(:by AS VARCHAR) WHERE NOT EXISTS ("
    "SELECT 1 FROM fin_tx_links WHERE event_id = :ev AND kind = 'receipt') "
    "ON CONFLICT DO NOTHING")  # без цели: ловит и пару, и ux_fin_tx_links_one_receipt (миграция 110)
_CLAIMED = text("SELECT DISTINCT event_id FROM fin_tx_links WHERE kind = 'receipt'")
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
        by_id = {r[0]: Tx(r[0], r[1], Decimal(r[2]), r[3], r[4], operation_ids(r[6]),
                          r[5] == CONFIRMED_OWNER) for r in txs}
        cands: dict[int, list[Cand]] = {i: [] for i in by_id}
        for r in (await s.execute(_CANDS.bindparams(veranda_mail_pattern=veranda_mail_pattern()),
                                {"ids": list(by_id), "w": window_days})).all():
            cands[r[0]].append(Cand(r[1], r[2], r[3], r[4], r[5]))
        claimed = {r[0] for r in (await s.execute(_CLAIMED)).all()}
        for tx_id, tx in by_id.items():
            report.transactions += 1
            after = max(after, tx_id)
            d = decide(tx, cands[tx_id], window_days, frozenset(claimed))
            if d.auto:
                report.with_candidates += 1
                report.auto += 1
                claimed.add(d.auto[0].event_id)
                if apply:
                    await s.execute(_DROP_REVIEW, {"tx": tx_id, "by": REVIEW})
                    res = await s.execute(_PUT_AUTO, {"tx": tx_id, "ev": d.auto[0].event_id,
                                                      "conf": d.auto[1], "by": AUTO})
                    if res.rowcount:
                        report.written += 1
                    else:  # чек уже занят другим прогоном или подтверждением — только предложение
                        report.taken += 1
                        res = await s.execute(_PUT, {"tx": tx_id, "ev": d.auto[0].event_id,
                                                     "kind": KIND_CANDIDATE, "conf": d.auto[1],
                                                     "by": REVIEW})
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
    f"WHERE NOT ({veranda_mail_sql('e')}) AND l.decided_by = :by ORDER BY l.confidence DESC, l.tx_id LIMIT :lim")
_UNMATCHED = text(
    "SELECT m.event_id, m.amount, m.currency, m.origin, m.occurred_at, m.excerpt FROM event_money m "
    f"JOIN events e ON e.id = m.event_id AND NOT ({veranda_mail_sql('e')}) "
    "WHERE m.origin IN ('attachment', 'media') AND m.occurred_at >= :start "
    "AND NOT EXISTS (SELECT 1 FROM fin_tx_links l WHERE l.event_id = m.event_id "
    "AND l.kind = 'receipt') ORDER BY m.occurred_at DESC LIMIT :lim")


async def review_list(s: AsyncSession, limit: int = 100) -> list[dict]:
    """Сомнительные пары «операция — событие» с уровнем уверенности для показа владельцу."""
    rows = (await s.execute(_REVIEW_LIST.bindparams(veranda_mail_pattern=veranda_mail_pattern()),
                            {"by": REVIEW, "lim": limit})).mappings().all()
    return [dict(r) for r in rows]


async def unmatched_receipts(s: AsyncSession, months: int = 12, limit: int = 100) -> list[dict]:
    """Чеки из вложений и документов без операции — «нет операции» (метка не пишется в базу)."""
    start = utc_naive_now() - timedelta(days=30 * months)
    rows = (await s.execute(_UNMATCHED.bindparams(veranda_mail_pattern=veranda_mail_pattern()),
                            {"start": start, "lim": limit})).mappings().all()
    return [dict(r) for r in rows]


async def decide_review(s: AsyncSession, tx_id: int, event_id: int, accept: bool) -> bool:
    """Решение владельца по предложенной паре. Принять — связь `receipt` от `owner`, остальные
    предложения по операции снимаются; отклонить — пара помнится как `receipt_rejected`."""
    kind, by = (KIND_RECEIPT, OWNER) if accept else (KIND_REJECTED, OWNER_REJECTED)
    try:
        res = await s.execute(text(
            "UPDATE fin_tx_links SET kind = :kind, decided_by = :by WHERE tx_id = :tx "
            "AND event_id = :ev AND decided_by = :review "
            f"AND EXISTS (SELECT 1 FROM events e WHERE e.id = :ev AND NOT ({veranda_mail_sql('e')}))"),
            {"kind": kind, "by": by, "tx": tx_id, "ev": event_id, "review": REVIEW,
             "veranda_mail_pattern": veranda_mail_pattern()})
    except IntegrityError:  # чек уже связан с другой операцией (ux_fin_tx_links_one_receipt)
        await s.rollback()
        return False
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
