"""Дозаполнение `event_money` по готовому тексту событий за N месяцев.

Идемпотентно: повторный запуск не плодит строки (`ON CONFLICT DO NOTHING`), а
`after_id` позволяет продолжить с места остановки. Модель не вызывается, внешних
запросов нет — нагрузка только на базу, поэтому между пачками короткая пауза.
Границы — те же, что у `/context/transaction`: проект personal, точные пары
(источник, аккаунт) из `VERA_FINANCE_SOURCES`, скрытые события не берутся.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text

from vera_shared.db.engine import allow_longer, get_session
from vera_shared.events.visibility import NOT_HIDDEN_SQL
from vera_shared.money.fact_store import save_facts
from vera_shared.money.facts import extract_facts
from vera_shared.money.finance_scope import PERSONAL_PROJECT, finance_scope
from vera_shared.projects.source_identity import veranda_mail_pattern, veranda_mail_sql
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger("event-money-backfill")

#: Проход по тексту всех событий, дольше общего срока запроса.
SCAN_S = 300


@dataclass
class Report:
    apply: bool
    scanned: int = 0
    with_money: int = 0
    facts: int = 0
    added: int = 0
    last_id: int = 0


def _scope_sql(pairs: list[tuple[str, str]]) -> tuple[str, dict]:
    params: dict = {}
    conds = []
    for i, (source, account) in enumerate(pairs):
        conds.append(f"(source = :s{i} AND account = :a{i})")
        params[f"s{i}"], params[f"a{i}"] = source, account
    return "(" + " OR ".join(conds) + ")", params


async def run(apply: bool, months: int = 12, batch: int = 500, pause: float = 0.3,
              after_id: int = 0, limit: int | None = None,
              since: datetime | None = None) -> Report:
    """`since` перекрывает `months` (ночной хвост: последние сутки-двое)."""
    report = Report(apply=apply, last_id=after_id)
    pairs = sorted(finance_scope())
    if not pairs:
        return report
    scope, params = _scope_sql(pairs)
    params["veranda_mail_pattern"] = veranda_mail_pattern()
    start = since or (utc_naive_now() - timedelta(days=30 * months))
    sql = text(
        "SELECT id, occurred_at, content_text FROM events WHERE id > :after "
        f"AND occurred_at >= :start AND project = :project AND {scope} AND {NOT_HIDDEN_SQL} "
        f"AND NOT ({veranda_mail_sql('events')}) "
        "AND content_text ~ '[0-9]' ORDER BY id LIMIT :lim")
    while limit is None or report.scanned < limit:
        size = batch if limit is None else min(batch, limit - report.scanned)
        async with get_session() as s:
            await allow_longer(s, statement_s=SCAN_S)
            rows = (await s.execute(sql, {**params, "after": report.last_id, "start": start,
                                          "project": PERSONAL_PROJECT, "lim": size})).all()
            if not rows:
                return report
            for event_id, occurred_at, content in rows:
                facts = extract_facts(content)
                report.scanned += 1
                report.last_id = event_id
                if not facts:
                    continue
                report.with_money += 1
                report.facts += len(facts)
                if apply:
                    report.added += await save_facts(s, event_id, occurred_at, facts)
            if apply:
                await s.commit()
        log.info("до id=%d: просмотрено %d, с суммами %d, добавлено %d",
                 report.last_id, report.scanned, report.with_money, report.added)
        await asyncio.sleep(pause)
    return report
