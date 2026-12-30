"""Read-only personal monobank adapter. No webhooks or payment endpoints."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from decimal import Decimal

import httpx
from vera_shared.redact_view import redact_view

from dashboard.console.studio_team import state as st

OWNERS = {"self": "Мои", "mother": "Мама"}
CURRENCIES = {980: "UAH", 840: "USD", 978: "EUR", 826: "GBP", 985: "PLN", 203: "CZK"}
WINDOW = 31 * 86400
PAGE = 500
TEXTS = {"description": "description", "counterparty": "counterName"}
TEXT_LIMIT = 300


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def money(minor: int) -> str:
    if type(minor) is not int:
        raise ValueError
    return format(Decimal(minor).scaleb(-2), "f")


def texts(row: dict) -> dict[str, str]:
    """Bank wording for one movement; a field the bank left out stays absent."""
    found = {name: row.get(source) for name, source in TEXTS.items()}
    return {name: redact_view(" ".join(value.split()))[:TEXT_LIMIT]
            for name, value in found.items() if isinstance(value, str) and value.strip()}


async def _get(token: str, path: str):
    async with httpx.AsyncClient(timeout=25, follow_redirects=False, trust_env=False) as client:
        response = await client.get("https://api.monobank.ua/personal/" + path, headers={"X-Token": token})
    if response.status_code != 200:
        raise ValueError
    return response.json()


async def profile(token: str, owner: str) -> tuple[str, list]:
    result = await _get(token, "client-info")
    person = digest(result["clientId"])
    accounts = {}
    for row in result["accounts"]:
        ref = row["id"]
        if not re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", ref):
            raise ValueError
        key = digest(person + ":" + ref)
        cur = CURRENCIES.get(row["currencyCode"])
        if not cur:
            raise ValueError
        # One account may have several linked payment cards and one balance.
        suffixes = sorted({card[-4:] for card in row.get("maskedPan", []) if re.fullmatch(r"\d{4}", card[-4:])})
        tail = " / ".join(suffixes) if suffixes else "Счёт"
        name = f"mono · {OWNERS[owner]} · {tail[:56]} · {key[:6]}"
        credit = row["creditLimit"]
        if type(credit) is not int or type(row["balance"]) is not int or credit < 0:
            raise ValueError
        accounts[key] = {"key": key, "account": name, "currency": cur, "credit": credit,
                         "net": money(row["balance"] - credit), "ref": ref}
    if not accounts:
        raise ValueError
    return person, list(accounts.values())


async def statement(token: str, account: dict, start: int, end: int) -> tuple[dict, int]:
    if not 0 <= end - start <= WINDOW:
        raise ValueError
    ref = account["ref"]
    if not re.fullmatch(r"[A-Za-z0-9_=-]{1,128}", ref):
        raise ValueError
    rows = await _get(token, f"statement/{ref}/{start}/{end}")
    if not isinstance(rows, list):
        raise ValueError
    items = {}
    for r in rows:
        ts = r["time"]
        if not start <= ts <= end or type(ts) is not int or not r["id"]:
            raise ValueError
        local = datetime.fromtimestamp(ts, st.TZ)
        key = digest(account["key"] + ":" + r["id"])
        transfer = bool(re.search(r"переказ|перевод|transfer|поповнення карт", r.get("description") or "", re.I))
        # amount and balance are in the account currency, unlike operationAmount.
        items[key] = {"at": ts, "day": local.date().isoformat(), "amount": money(r["amount"]),
                      "balance": money(r["balance"]), "hold": bool(r.get("hold")),
                      "transfer": transfer, **({"atm": True} if r.get("mcc") == 6011 else {}), **texts(r)}
    # Keep the boundary second inclusive, deduplicate via statement id.
    following = min(r["time"] for r in rows) if len(rows) >= PAGE else start - 1
    if following >= end and len(rows) >= PAGE:
        raise ValueError
    return items, following
