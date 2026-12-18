"""Текущие курсы: Монобанк (UAH), рынок (USD/VND), Bybit (крипто). Каждый — [(base, quote, rate, источник)]."""
from __future__ import annotations

import os
from decimal import Decimal, InvalidOperation

import httpx

Rate = tuple[str, str, Decimal, str]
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


async def monobank() -> list[Rate]:
    """USD/UAH и EUR/UAH: середина покупки и продажи."""
    out: list[Rate] = []
    for row in await _get("https://api.monobank.ua/bank/currency"):
        a, b = MONO_CODES.get(row.get("currencyCodeA")), MONO_CODES.get(row.get("currencyCodeB"))
        if a in ("USD", "EUR") and b == "UAH":
            mid = ((_positive(row["rateBuy"]) + _positive(row["rateSell"])) / 2
                   if "rateBuy" in row else _positive(row["rateCross"]))
            out.append((a, b, mid, MONOBANK))
    return out


async def usd_vnd() -> list[Rate]:
    """Рыночный курс USD/VND (fawazahmed0/currency-api, без ключа)."""
    body = await _get("https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json")
    return [("USD", "VND", _positive(body["usd"]["vnd"]), CURRENCY_API)]


async def bybit(coins: tuple[str, ...] = CRYPTO) -> list[Rate]:
    """Последняя цена <монета>USDT на споте одним запросом."""
    body = await _get("https://api.bybit.com/v5/market/tickers", category="spot")
    last = {t["symbol"]: t["lastPrice"] for t in body["result"]["list"]}
    return [(c, "USDT", _positive(last[f"{c}USDT"]), BYBIT) for c in coins if f"{c}USDT" in last]
