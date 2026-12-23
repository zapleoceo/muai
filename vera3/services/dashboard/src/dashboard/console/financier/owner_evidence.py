"""What ties a project message to the owner's own money: a posting near it, or his account or transfer on the photo.

Only the accounts already confirmed in Finance are compared. No personal data lives in the code.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from vera_shared.inbox import business
from vera_shared.money.facts import extract_facts

from dashboard.console.finance import scope
from dashboard.console.financier import deps_ledger
from dashboard.console.financier.deps import Unavailable, naive

log = logging.getLogger(__name__)
MATCH = timedelta(days=3)  # the same window as the receipt matching
Row = dict[str, Any]
# How the source of a confirmed reference ("mono:…") is named on a screenshot.
_PROVIDERS = {"mono": re.compile(r"\b(?:monobank|монобанк)", re.I), "bybit": re.compile(r"\bbybit", re.I)}
# The last four digits: after a mask, next to the word "card" or "account", or at the end of a full number.
_TAILS = re.compile(
    r"(?:[*•·#]|[xхXХ]{2}|\.{2}|…)\s*(\d{4})(?!\d)|"
    r"\b(?:карт|сч[её]т|card|account|visa|mastercard|thẻ|tài khoản)\D{0,15}(\d{4})(?!\d)|"
    r"(?<!\d)(?:\d[ -]?){8,15}(\d{4})(?!\d)", re.I)
_NAME_TAIL = re.compile(r"(?<!\w)\d{4}(?!\w)")  # an account is named by the endings of its cards
_GENERIC = re.compile(r"перевод|переказ|попол|попов|налич|готівк|комисс|коміс|transfer|cash|fee|withdraw|deposit", re.I)
_MIN_NAME = 5


async def same_sum(refs: set[str], money: list[Row]) -> dict[int, int] | Unavailable:
    """Event -> the first posting with the same sum and currency within `MATCH` of it."""
    found = await deps_ledger.with_amounts(refs, {abs(m["amount"]) for m in money})
    if isinstance(found, Unavailable):
        return found
    result: dict[int, int] = {}
    for m in money:
        for tx in found:
            if (abs(tx["amount"]) == abs(m["amount"]) and str(tx["currency"]).upper() == str(m["currency"]).upper()
                    and abs(naive(tx["at"]) - naive(m["occurred_at"])) <= MATCH):
                result.setdefault(m["event_id"], tx["id"])
    return result


def _words(value: str | None) -> str:
    return f" {' '.join(re.findall(r'[^\W_]+', str(value or '').casefold()))} "


async def matched(refs: set[str], messages: Iterable[Row]) -> dict[int, int] | Unavailable:
    """Message -> a posting near it: the same sum, or a counterparty named on the photo.

    The sums come from the text when nobody stored them. A receipt in another currency has only the name in common.
    """
    messages = list(messages)
    money = [{"event_id": m["id"], "occurred_at": m["at"], **fact} for m in messages for fact in (
        m["money"] or [{"amount": f.amount, "currency": f.currency} for f in extract_facts(m["content"])])]
    result = await same_sum(refs, money)
    photos = [(m["id"], naive(m["at"]), _words(business.seen(m))) for m in messages if business.seen(m).strip()]
    if isinstance(result, Unavailable) or not photos:
        return result
    postings = await deps_ledger.since(refs, (min(at for _, at, _ in photos) - MATCH).date())
    if isinstance(postings, Unavailable):
        return postings
    for tx in postings:
        names = {_words(tx[field]) for field in ("counterparty_raw", "description") if not _GENERIC.search(tx[field] or "")}
        for ident, at, text in photos:
            if abs(naive(tx["at"]) - at) <= MATCH and any(len(n.strip()) >= _MIN_NAME and n in text for n in names):
                result.setdefault(ident, tx["id"])
    return result


async def shown(message: Row) -> bool:
    """The photo or the file itself shows the owner's account, a payment to him or a transfer with an unread side."""
    seen = business.seen(message)
    if business.owner_payment(seen):
        return True
    tails = {tail for found in _TAILS.findall(seen) for tail in found if tail}
    named = {source for source, pattern in _PROVIDERS.items() if pattern.search(seen)}
    if not tails and not named:
        return False
    try:
        refs = await scope.confirmed_refs()
        if not refs or named & {ref.partition(":")[0] for ref in refs}:
            return True
        names = await deps_ledger.account_names(refs) if tails else []
    except Exception as exc:  # noqa: BLE001 — an account nobody could compare may be the owner's
        log.warning("financier: accounts unavailable: %s", type(exc).__name__)
        return True
    return isinstance(names, Unavailable) or any(tails & set(_NAME_TAIL.findall(name)) for name in names)
