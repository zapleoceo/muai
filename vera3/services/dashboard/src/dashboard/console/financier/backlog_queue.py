"""Очередь неразобранных операций. Повод для разбора вычисляет сам запрос, полного обхода разобранных нет.

Поводы: bank_rule — банк сам назвал платёж, а разбор этого ещё не учёл;
new — не разбиралась; error — был сбой; changed — изменилась сама операция или ответ владельца;
explained — появилось объяснение F5; undone — владелец отменил запись кода или сузил правило; owner_rule — новое правило владельца подходит к операции;
transfer — нашлась вторая половина перевода между своими
счетами или владелец отклонил эту пару; receipt — подтверждён чек; document — в Вере появилась та же сумма; rules — модель решала по прежним правилам.

Состояние очереди хранит `backlog_state`, общие части запроса и правила владельца — `backlog_reads`.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, bindparam
from vera_shared.db.engine import get_session
from vera_shared.events.visibility import not_hidden_sql
from vera_shared.finance import auto_journal
from vera_shared.inbox.finance_source import POSTINGS
from vera_shared.projects.source_identity import veranda_mail_pattern

from dashboard.console.financier import backlog_reads, bank_rule
from dashboard.console.financier.backlog_reads import FROM, bind_lists, known_column
from dashboard.console.financier.deps import personal_event_sql
from dashboard.console.financier.journal import waiting_for_owner
from dashboard.console.financier.review_memory import MAX_ATTEMPTS, RETRY_AFTER

DOCUMENT_DAYS = 34  # месяц операции и три дня вокруг неё


def _near(s: Any) -> str:
    """Сумма в Вере рядом с операцией по времени: разбор ищет чек в месяце операции и три дня вокруг неё. Границы дат
    дают индексу `ix_event_money_amount_time` прочитать немного строк."""
    if s.get_bind().dialect.name == "sqlite":
        return f"m.occurred_at BETWEEN datetime(t.at, '-{DOCUMENT_DAYS} days') AND datetime(t.at, '+{DOCUMENT_DAYS} days')"
    at, span = "(t.at AT TIME ZONE 'UTC')", f"interval '{DOCUMENT_DAYS} days'"
    return f"m.occurred_at BETWEEN {at} - {span} AND {at} + {span}"


def _due(s: Any) -> str:
    """Причина стоять в очереди или NULL."""
    visible = f"{not_hidden_sql('e')} AND {personal_event_sql(s)}"
    return (
        "SELECT t.id, t.at, CASE WHEN s.subject IS NULL THEN 'new' WHEN s.outcome <> 'done' THEN 'error'"
        " WHEN t.updated_at > s.updated_at THEN 'changed'"
        " WHEN EXISTS (SELECT 1 FROM fin_explanations x WHERE x.tx_id = t.id AND x.explained_at > s.updated_at) THEN 'explained'"
        f" WHEN EXISTS (SELECT 1 FROM fin_auto_journal j WHERE j.tx_id = t.id AND j.action IN {auto_journal.BY_OWNER}"
        " AND j.at > s.updated_at) THEN 'undone'"
        " WHEN t.id IN :renewed THEN 'owner_rule' WHEN t.id IN :paired THEN 'transfer'"
        " WHEN EXISTS (SELECT 1 FROM fin_tx_links l JOIN events e ON e.id = l.event_id"
        f" WHERE l.tx_id = t.id AND l.kind = 'receipt' AND {visible} AND NOT EXISTS (SELECT 1"
        " FROM financier_seen k WHERE k.subject = 'receipt:' || CAST(t.id AS TEXT) || ':'"
        " || CAST(l.event_id AS TEXT))) THEN 'receipt'"
        " WHEN EXISTS (SELECT 1 FROM event_money m JOIN events e ON e.id = m.event_id"
        f" WHERE m.amount = abs(t.amount) AND {_near(s)} AND upper(m.currency) = upper(t.currency)"
        f" AND m.created_at > s.updated_at AND {visible}) THEN 'document'"
        " WHEN t.id IN :banked THEN 'bank_rule'"
        " WHEN s.fingerprint LIKE 'm%' AND s.fingerprint NOT LIKE :version THEN 'rules' END AS reason,"
        f" {known_column()},"
        " CASE WHEN (s.outcome <> 'done' AND s.attempts >= :attempts AND s.updated_at > :retry)"
        " OR EXISTS (SELECT 1 FROM financier_seen f WHERE f.subject = 'retry:tx:' || CAST(t.id AS TEXT)"
        " AND f.outcome <> 'done' AND f.attempts >= :attempts AND f.updated_at > :retry) THEN 1 ELSE 0 END AS held"
        f" {FROM}")


async def _params(refs: set[str], version: str, now: datetime, paired: Iterable[int],
                  only: Iterable[int] | None = None) -> dict[str, Any]:
    return {**await backlog_reads.ruled_ids(refs, only), "paired": sorted(paired), "refs": sorted(refs), "kinds": list(POSTINGS), "version": f"m{version}:%", "attempts": MAX_ATTEMPTS,
            "retry": now - RETRY_AFTER, "veranda_mail_pattern": veranda_mail_pattern()}


async def due(refs: set[str], version: str, now: datetime, *, fresh: datetime, after: int = 0,
              limit: int = 50, skip: set[int] | None = None, paired: Iterable[int] = (),
              banked: Iterable[int] | None = None, only: list[int] | None = None) -> list[int]:
    """Следующая пачка по кругу от курсора. Свежие новые операции разбирает дневной проход.

    `skip` — операции, которые ждут ответа модели: они не занимают места в пачке.
    `paired` — операции, у которых нашлась пара (`transfer_scan`): это отдельный повод для разбора.
    `banked` — то же для операций, которые назвал банк; None: сверить журнал целиком, для отчёта.
    `only` — ответить лишь об этих операциях, остальной журнал не читать.
    """
    if not refs:
        return []
    base = {**await _params(refs, version, now, paired, only), "only": only or [],
            "banked": await bank_rule.unreviewed(refs, only) if banked is None else sorted(banked)}
    async with get_session() as s:
        stmt, params = bind_lists(
            f"SELECT id FROM ({_due(s)}) q WHERE reason IS NOT NULL AND held = 0"
            " AND (reason NOT IN ('new', 'error') OR at < :fresh) AND id NOT IN :skip"
            f"{'' if only is None else ' AND id IN :only'}"
            " ORDER BY CASE WHEN id > :after THEN 0 ELSE 1 END, id LIMIT :limit",
            {**base, "fresh": fresh, "after": after, "limit": limit, "skip": sorted(skip or ())})
        return list((await s.execute(stmt.bindparams(
            bindparam("fresh", type_=DateTime(timezone=True)), bindparam("skip", expanding=True)), params)).scalars())


async def progress(refs: set[str], version: str, now: datetime, paired: Iterable[int] = (),
                   banked: Iterable[int] | None = None) -> dict[str, Any]:
    """`done` — объяснены, `unknown` — проверены, но объяснения нет, `left` — ждут разбора.

    `asked` — та часть `unknown`, о которой уже открыт вопрос или предложение. Об остальных нет ничего.
    """
    if not refs:
        return {"total": 0, "done": 0, "unknown": 0, "asked": 0, "left": 0, "reasons": {}}
    base = {**await _params(refs, version, now, paired), "banked": await bank_rule.unreviewed(refs) if banked is None else sorted(banked),
            "asked": sorted(await waiting_for_owner())}
    async with get_session() as s:
        stmt, params = bind_lists(
            "SELECT CASE WHEN held = 1 AND reason IS NOT NULL THEN 'retry_later'"
            " WHEN reason IS NOT NULL THEN reason WHEN known = 1 THEN '' WHEN id IN :asked THEN 'asked' ELSE 'unknown' END AS why, count(*) AS n"
            f" FROM ({_due(s)}) q GROUP BY 1", base)
        found = {why: int(n) for why, n in await s.execute(stmt, params)}
    done, asked = found.pop("", 0), found.pop("asked", 0)
    unknown = asked + found.pop("unknown", 0)
    left = sum(found.values())
    return {"total": done + unknown + left, "done": done, "unknown": unknown, "asked": asked, "left": left,
            "reasons": dict(sorted(found.items()))}
