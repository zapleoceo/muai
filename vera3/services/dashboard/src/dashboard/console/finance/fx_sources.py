"""Текущие курсы: Монобанк (UAH), рынок (USD/VND, USD/USDT), Bybit (крипто).
Каждый — [(base, quote, rate, источник, время котировки по данным источника, UTC)]."""
from __future__ import annotations

import os
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

import httpx

Rate = tuple[str, str, Decimal, str, datetime]
MONOBANK, CURRENCY_API, BYBIT = "monobank", "currency-api", "bybit"
MONO_CODES = {840: "USD", 978: "EUR", 980: "UAH"}
CRYPTO = tuple(os.environ.get("VERA_FX_CRYPTO", "BTC,ETH,SOL,TON,BNB,XRP,DOGE,TRX,USDC").replace(" ", "").split(","))
FAILURES = (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation)


def _positive(value) -> Decimal:
    rate = Decimal(str(value))
    if not rate.is_finite() or rate <= 0:
        raise ValueError("rate")
    return rate


async def _get(url: str, **params) -> object:
    async with httpx.AsyncClient(trust_env=False, follow_redirects=True, timeout=20) as c:
        r = await c.get(url, params=params)
        r.raise_for_status()
        return r.json()


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC).replace(tzinfo=None)


async def monobank() -> list[Rate]:
    """USD/UAH и EUR/UAH: середина покупки и продажи; время — поле date котировки банка."""
    out: list[Rate] = []
    for row in await _get("https://api.monobank.ua/bank/currency"):
        a, b = MONO_CODES.get(row.get("currencyCodeA")), MONO_CODES.get(row.get("currencyCodeB"))
        if a in ("USD", "EUR") and b == "UAH":
            mid = ((_positive(row["rateBuy"]) + _positive(row["rateSell"])) / 2
                   if "rateBuy" in row else _positive(row["rateCross"]))
            out.append((a, b, mid, MONOBANK, _utc(row["date"])))
    return out


async def usd_vnd() -> list[Rate]:
    """Рыночные USD/VND и USD/USDT (fawazahmed0/currency-api, без ключа); время — дата файла источника."""
    body = await _get("https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json")
    at = datetime.combine(date.fromisoformat(body["date"]), datetime.min.time())
    return [("USD", "VND", _positive(body["usd"]["vnd"]), CURRENCY_API, at),
            ("USD", "USDT", _positive(body["usd"]["usdt"]), CURRENCY_API, at)]


async def usd_on(day: str) -> dict[str, str]:
    """Рыночный курс доллара к гривне, евро и донгу за этот день (тот же currency-api, файл дня)."""
    body = await _get(f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{day}/v1/currencies/usd.json")
    return {code: str(_positive(body["usd"][code.lower()])) for code in ("VND", "UAH", "EUR")}


async def bybit(coins: tuple[str, ...] = CRYPTO) -> list[Rate]:
    """Последняя цена <монета>USDT на споте одним запросом; время — time ответа биржи."""
    body = await _get("https://api.bybit.com/v5/market/tickers", category="spot")
    at = _utc(int(body["time"]) / 1000)
    last = {t["symbol"]: t["lastPrice"] for t in body["result"]["list"]}
    return [(c, "USDT", _positive(last[f"{c}USDT"]), BYBIT, at) for c in coins if f"{c}USDT" in last]
