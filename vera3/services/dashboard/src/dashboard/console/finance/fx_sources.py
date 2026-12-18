"""Сборщики курсов. Каждый возвращает [(день, base, quote, rate, источник)]; сеть только здесь."""
from __future__ import annotations

import asyncio
import os
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import httpx

Rate = tuple[date, str, str, Decimal, str]
NBU, MONOBANK, CURRENCY_API, BYBIT = "nbu", "monobank", "currency-api", "bybit"
NBU_CODES = ("USD", "EUR")
MONO_CODES = {840: "USD", 978: "EUR", 980: "UAH"}
CRYPTO = tuple(os.environ.get("VERA_FX_CRYPTO", "BTC,ETH,SOL,TON,BNB,XRP,DOGE,TRX,USDC").replace(" ", "").split(","))
FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation)
_KYIV = timezone(timedelta(hours=2))


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(trust_env=False, follow_redirects=True, timeout=20)


def _positive(value) -> Decimal:
    rate = Decimal(str(value))
    if not rate.is_finite() or rate <= 0:
        raise ValueError("rate")
    return rate


async def nbu(start: date, end: date) -> list[Rate]:
    """Официальный курс НБУ: гривен за единицу валюты на дату вступления в силу."""
    out: list[Rate] = []
    async with _client() as c:
        for code in NBU_CODES:
            r = await c.get("https://bank.gov.ua/NBU_Exchange/exchange_site", params={
                "start": start.strftime("%Y%m%d"), "end": end.strftime("%Y%m%d"),
                "valcode": code.lower(), "sort": "exchangedate", "order": "asc", "json": ""})
            r.raise_for_status()
            for row in r.json():
                day = datetime.strptime(row["exchangedate"], "%d.%m.%Y").date()
                out.append((day, code, "UAH", _positive(row["rate_per_unit"]), NBU))
    return out


async def monobank(today: date | None = None) -> list[Rate]:
    """Текущий курс Монобанка (середина покупки и продажи). Истории публичный API не отдаёт."""
    day = today or datetime.now(_KYIV).date()
    async with _client() as c:
        r = await c.get("https://api.monobank.ua/bank/currency")
        r.raise_for_status()
    out: list[Rate] = []
    for row in r.json():
        a, b = MONO_CODES.get(row.get("currencyCodeA")), MONO_CODES.get(row.get("currencyCodeB"))
        if a in ("USD", "EUR") and b == "UAH":
            if "rateBuy" in row and "rateSell" in row:
                mid = (_positive(row["rateBuy"]) + _positive(row["rateSell"])) / 2
            else:
                mid = _positive(row["rateCross"])
            out.append((day, a, b, mid, MONOBANK))
    return out


async def _vnd_day(c: httpx.AsyncClient, day: date) -> Rate | None:
    for url in (f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{day}/v1/currencies/usd.json",
                f"https://{day}.currency-api.pages.dev/v1/currencies/usd.json"):
        try:
            r = await c.get(url)
            if r.status_code == 404:
                continue
            r.raise_for_status()
            body = r.json()
            return (date.fromisoformat(body["date"]), "USD", "VND", _positive(body["usd"]["vnd"]), CURRENCY_API)
        except FAILURES:
            continue
    return None


async def usd_vnd(days: list[date]) -> list[Rate]:
    """Дневной рыночный курс USD/VND (fawazahmed0/currency-api: без ключа, история по датам)."""
    gate = asyncio.Semaphore(6)
    async with _client() as c:
        async def one(day: date) -> Rate | None:
            async with gate:
                return await _vnd_day(c, day)
        found = await asyncio.gather(*(one(d) for d in days))
    # Файл за дату без публикации отдаёт соседний день: берём только совпавшие даты.
    return [r for d, r in zip(days, found, strict=True) if r and r[0] == d]


async def bybit(start: date, end: date, coins: tuple[str, ...] = CRYPTO) -> list[Rate]:
    """Закрытие дневной свечи <COIN>USDT (UTC), только завершённые дни."""
    last_closed = datetime.now(UTC).date() - timedelta(days=1)
    end = min(end, last_closed)
    out: list[Rate] = []
    async with _client() as c:
        for coin in coins:
            cursor_end = int(datetime(end.year, end.month, end.day, tzinfo=UTC).timestamp() * 1000)
            begin = int(datetime(start.year, start.month, start.day, tzinfo=UTC).timestamp() * 1000)
            while cursor_end >= begin:
                r = await c.get("https://api.bybit.com/v5/market/kline", params={
                    "category": "spot", "symbol": f"{coin}USDT", "interval": "D",
                    "start": begin, "end": cursor_end, "limit": 1000})
                r.raise_for_status()
                body = r.json()
                if body.get("retCode") != 0:
                    break  # пары нет на споте — для монеты просто нет курса
                rows = body["result"]["list"]
                if not rows:
                    break
                for row in rows:
                    day = datetime.fromtimestamp(int(row[0]) / 1000, UTC).date()
                    out.append((day, coin, "USDT", _positive(row[4]), BYBIT))
                oldest = min(int(row[0]) for row in rows)
                if len(rows) < 1000 or oldest <= begin:
                    break
                cursor_end = oldest - 1
    return out
