"""SQL кандидатов к транзакции: личные события в окне дат, где встречается число суммы.

Граница — то же правило, что у Финансов пульта (`vera_shared.money.finance_scope`):
проект personal и точные пары (источник, аккаунт) из `VERA_FINANCE_SOURCES`. Пустой
список — кандидатов нет, как Финансы при пустом списке выключены.
`event_money` (098) — индекс по сумме; регулярка в базе только отсекает строки без нужного числа (окно дат идёт по индексу
`ix_events_occurred_at`); сумму и валюту проверяет `tx_match` по тексту.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.events.visibility import NOT_HIDDEN_SQL
from vera_shared.money.finance_scope import PERSONAL_PROJECT, finance_scope
from vera_shared.projects.source_identity import veranda_mail_pattern, veranda_mail_sql

#: Разделители разрядов: «1,500», «1.500», «1 500», неразрывные пробелы.
GROUP_SEP = "[.,   ]"
ROW_LIMIT = 300


@dataclass(frozen=True)
class Row:
    id: int
    source: str
    occurred_at: datetime
    content_text: str
    author: str | None


def integer_pattern(amount: Decimal) -> str:
    """Целая часть суммы с необязательными разделителями разрядов: 1500 → 1[., ]?500."""
    digits = str(int(amount))
    head = len(digits) % 3 or 3
    groups = [digits[:head]] + [digits[i:i + 3] for i in range(head, len(digits), 3)]
    return f"{GROUP_SEP}?".join(groups)


def _pairs_sql(pairs: list[tuple[str, str]]) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {}
    conds = []
    for i, (source, account) in enumerate(pairs):
        conds.append(f"(source = :s{i} AND account = :a{i})")
        params[f"s{i}"], params[f"a{i}"] = source, account
    return "(" + " OR ".join(conds) + ")", params


async def rows_with_amount(s: AsyncSession, amount: Decimal, start: datetime,
                           end: datetime) -> list[Row]:
    """Кандидаты: события с этой суммой в `event_money` (индекс) и по тексту (запас).

    `event_money` отдаёт то, что нашли бэкфилл и вложения (в том числе в PDF и чеках),
    регулярка по тексту добирает суммы без валюты и свежие события до ночного прогона.
    Таблицы до миграции 098 нет — тогда работает одна регулярка.
    """
    pairs = sorted(finance_scope())
    if not pairs:
        return []
    scope_sql, params = _pairs_sql(pairs)
    base = ("SELECT id, source, occurred_at, content_text, metadata->>'author_label' AS author "
            "FROM events WHERE occurred_at >= :start AND occurred_at < :end "
            f"AND project = :project AND {scope_sql} AND {NOT_HIDDEN_SQL} "
            f"AND NOT ({veranda_mail_sql('events')}) ")
    params["veranda_mail_pattern"] = veranda_mail_pattern()
    params.update(start=start, end=end, project=PERSONAL_PROJECT, lim=ROW_LIMIT,
                  rx=f"(^|[^0-9]){integer_pattern(amount)}([^0-9]|$)", amount=amount)
    by_text = text(base + "AND content_text ~ :rx ORDER BY occurred_at LIMIT :lim")
    by_money = text(
        base + "AND id IN (SELECT event_id FROM event_money WHERE amount = :amount "
        "AND occurred_at >= :start AND occurred_at < :end) ORDER BY occurred_at LIMIT :lim")
    rows: dict[int, Row] = {}
    try:
        async with s.begin_nested():
            rows.update({r[0]: Row(*r) for r in await s.execute(by_money, params)})
    except ProgrammingError:  # event_money ещё не создана
        pass
    rows.update({r[0]: Row(*r) for r in await s.execute(by_text, params)})
    return sorted(rows.values(), key=lambda r: r.occurred_at)[:ROW_LIMIT]
