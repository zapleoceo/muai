"""Public USD/UAH official rate for a narrow verified voice fallback; no model or credentials."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx

from vera_shared.voice_help.fact_route import PREFIX

NBU_URL = "https://bank.gov.ua/NBUStatService/v1/statdirectory/exchangeNew"
NBU_PUBLIC_SOURCE = "https://bank.gov.ua/en/markets/exchangerates"
KYIV = ZoneInfo("Europe/Kyiv")


def _parse(rows: object, checked: datetime) -> tuple[str, str] | None:
    day = checked.astimezone(KYIV).date()
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    if row.get("cc") != "USD" or row.get("exchangedate") != day.strftime("%d.%m.%Y"):
        return None
    try:
        rate = Decimal(str(row["rate"]))
        if not rate.is_finite() or rate <= 0:
            return None
    except (InvalidOperation, KeyError, ValueError):
        return None
    text = f"Официальный курс НБУ на {day:%d.%m.%Y}: {format(rate, 'f').replace('.', ',')} грн за 1 доллар США."
    # The rate is in force at the moment of the check, its day is in the text. Counting from the start of the
    # day would drop a rate received just before midnight.
    body = {"answer": text, "available": True, "checked_at": checked.isoformat(),
            "as_of": checked.isoformat(), "source_url": NBU_PUBLIC_SOURCE, "rate_type": "official NBU"}
    return PREFIX + json.dumps(body, ensure_ascii=False), text


async def nbu_public_rate() -> tuple[str, str] | None:
    """Fetch exactly today's official USD rate, fail closed on stale/invalid or inaccessible data."""
    day = datetime.now(UTC).astimezone(KYIV).date()
    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
            response = await client.get(NBU_URL, params={"valcode": "USD", "date": day.strftime("%Y%m%d"), "json": ""})
            response.raise_for_status()
            return _parse(response.json(), datetime.now(UTC))
    except (httpx.HTTPError, ValueError):
        return None
