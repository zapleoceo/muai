"""Admission and evidence capture for scoped, already imported bank facts."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256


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


def import_facts(scope: str, native: str, account: dict, row: dict, previous: dict | None) -> dict:
    """Materialize bank facts without classifying a debit/credit as an expense/income."""
    legacy = previous or {}
    captured = {
        "identity": sha256(f"mono:v1:{scope}:{native}".encode()).hexdigest(),
        "account": account["account"],
        "currency": account["currency"],
        "day": date.fromisoformat(row["day"]).isoformat(),
        "amount": format(Decimal(row["amount"]), "f"),
    }
    status = "hold" if row.get("hold") else "review"
    missing = ["категория", "плательщик", "назначение операции"]
    if row.get("transfer"):
        missing.append("встречный счёт")
    if row.get("hold"):
        missing.append("окончательное списание")
    # A provider replay cannot silently restore facts replaced after a collision.
    if legacy.get("status") == "conflict" or legacy.get("facts") not in (None, captured):
        if legacy.get("status") == "conflict":
            return legacy
        return {**legacy, "rev": legacy["rev"] + 1, "status": "conflict",
                "missing": [*missing, "новые сведения банка расходятся с исходными"]}
    result = {"facts": captured, "status": status, "missing": missing}
    if all(legacy.get(name) == value for name, value in result.items()):
        return legacy
    return {**result, "rev": legacy.get("rev", 0) + 1}
