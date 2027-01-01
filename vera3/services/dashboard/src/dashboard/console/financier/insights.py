"""Выводы Финансиста за последнюю полную неделю: что вышло за обычное и где риск. Считает код, ничего не пишет."""
from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from dashboard.console.finance import (
    bybit_setup,
    calendar_links,
    confidence,
    irregular,
    overview,
)

log = logging.getLogger(__name__)
MORE = Decimal("1.5")  # во столько раз неделя дороже обычной, чтобы о ней говорить
SHOWN = 3


def _money(value: Decimal, currency: str) -> str:
    return f"{value:,.0f} {currency}".replace(",", " ")


def _spending(book: list[dict], today: date, paid: dict) -> list[dict[str, Any]]:
    start, groups = irregular.last_week(book, today, paid=paid)
    found, unnamed = [], 0
    for usual, rows in groups:
        unnamed += sum(not row.get("category") for row in rows)
        total = sum((Decimal(row["amount"]) for row in rows), Decimal(0))
        if not usual or usual["confidence"] == confidence.LOW or total <= max(usual["high"], usual["center"] * MORE):
            continue
        top = sorted(rows, key=lambda row: Decimal(row["amount"]), reverse=True)[:SHOWN]
        found.append({"kind": "spending", "text": f"{usual['category']}: {_money(total, usual['currency'])} за неделю, "
                                                  f"обычно {_money(usual['center'], usual['currency'])}",
                      "facts": [f"{row['movement_day']} {row['title']}: {_money(Decimal(row['amount']), row['currency'])}" for row in top]})
    if unnamed:
        found.append({"kind": "gap", "text": f"Трат без категории: {unnamed}, сравнение по ним неполное", "facts": []})
    return [{**item, "from": start.isoformat(), "through": (start + timedelta(days=6)).isoformat()} for item in found]


def risks(outlook: dict[str, Any]) -> list[dict[str, Any]]:
    """Риск по плану: просрочка и месяц, в котором расходы больше поступлений."""
    found = []
    if late := outlook["overdue"]["items"]:
        found.append({"kind": "risk", "text": f"Просроченных платежей в плане: {late}", "facts": []})
    net = outlook["net_usd"]
    if net is not None and net < 0:
        found.append({"kind": "risk", "text": f"По плану на {outlook['days']} дней расходы больше поступлений на {_money(-net, 'USD')}",
                      "facts": []})
    return found


async def weekly(today: date, outlook: dict[str, Any]) -> list[dict[str, Any]] | None:
    """None — траты не прочитались: это «нет данных», а не «всё обычно». Ночной проход из-за этого не падает."""
    try:
        async with bybit_setup.active(optional=True):
            data = await overview.read(limit=None, named=True, balance_days=1)
        return risks(outlook) + _spending(data["items"], today, await calendar_links.paid_links())
    except Exception as exc:  # noqa: BLE001 — выводы не должны ронять сверку с планом
        log.warning("financier insights: %s", type(exc).__name__)
        return None
