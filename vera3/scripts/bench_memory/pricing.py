"""Цена вызова claude-haiku-5-5, $ за 1M токенов (claude-api skill, кэш 2026-11-03)."""
from __future__ import annotations

PRICE_IN, PRICE_OUT = 0.10, 0.50
# Промпт длиннее 100K токенов тарифицируется дороже — весь вызов.
PRICE_IN_BIG, PRICE_OUT_BIG = 0.50, 2.50
BIG_PROMPT_FROM = 100_000


def call_cost_usd(tokens_in: int, tokens_out: int) -> float:
    big = tokens_in > BIG_PROMPT_FROM
    price_in, price_out = (PRICE_IN_BIG, PRICE_OUT_BIG) if big else (PRICE_IN, PRICE_OUT)
    return (tokens_in * price_in + tokens_out * price_out) / 1_000_000
