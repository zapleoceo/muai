"""SQL кандидатов к транзакции: личные события в окне дат, где встречается число суммы.

Регулярка в базе только отсекает строки без нужного числа (окно дат идёт по индексу
`ix_events_occurred_at`); сумму и валюту проверяет `tx_match` по тексту.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.events.visibility import NOT_HIDDEN_SQL

#: Личные переписки и записи разговоров. Slack и прочие рабочие — вне Финансов (T1 §11).
PERSONAL_SOURCES = ("gmail", "telegram", "whatsapp", "instagram", "voice")
#: Разделители разрядов: «1,500», «1.500», «1 500», неразрывные пробелы.
GROUP_SEP = "[.,   ]"
ROW_LIMIT = 300

_SQL = text(
    "SELECT id, source, occurred_at, content_text, metadata->>'author_label' AS author "
    "FROM events WHERE occurred_at >= :start AND occurred_at < :end "
    f"AND source IN ({', '.join(repr(s) for s in PERSONAL_SOURCES)}) AND {NOT_HIDDEN_SQL} "
    "AND COALESCE(metadata->>'chat_kind', '') <> 'channel' "
    "AND content_text ~ :rx ORDER BY occurred_at LIMIT :lim")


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


async def rows_with_amount(s: AsyncSession, amount: Decimal, start: datetime,
                           end: datetime) -> list[Row]:
    rx = f"(^|[^0-9]){integer_pattern(amount)}([^0-9]|$)"
    res = await s.execute(_SQL, {"start": start, "end": end, "rx": rx, "lim": ROW_LIMIT})
    return [Row(*r) for r in res]
