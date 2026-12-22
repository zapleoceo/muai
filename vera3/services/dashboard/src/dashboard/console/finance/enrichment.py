"""Dry-run decision for a future authorized worker. Never writes to the ledger."""
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Evidence:
    provider: str
    scope: str
    movement_id: str
    settled: bool
    owner_verified: bool
    account: str
    currency: str
    signed_amount: Decimal | None
    day: str
    category: str = ""
    category_verified: bool = False
    transfer_or_reversal: bool = False


def inspect(evidence: Evidence, known: set[tuple[str, str, str]]) -> tuple[str, tuple[str, ...]]:
    """Use structured provider facts, not classifications guessed from message text."""
    key = (evidence.provider, evidence.scope, evidence.movement_id)
    missing = []
    if not all(key):
        missing.append("source_id")
    elif key in known:
        return "replay", ()
    if not evidence.settled:
        missing.append("settlement")
    if not evidence.owner_verified:
        missing.append("owner")
    if not evidence.account:
        missing.append("account")
    if not evidence.currency:
        missing.append("currency")
    amount = evidence.signed_amount
    if amount is None or not amount.is_finite() or not amount:
        missing.append("signed_amount")
    if not evidence.day:
        missing.append("day")
    if not evidence.category or not evidence.category_verified:
        missing.append("category")
    if evidence.transfer_or_reversal:
        missing.append("counterpart")
    return ("review", tuple(missing)) if missing else ("eligible", ())
