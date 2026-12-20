"""Deterministic inbox routes and their shared decision deadline."""

from dataclasses import dataclass

from vera_shared.inbox.sla import DECISION_SLA_MS


@dataclass(frozen=True)
class RuleHit:
    reaction: str
    rule: str


TRANSACTION_RULE = RuleHit("to_finance", "transaction")


def sla_state(decision_ms: int, breach: str | None) -> str:
    if breach in ("breach_model", "breach_queue"):
        return breach
    return "in_time" if decision_ms <= DECISION_SLA_MS else "late"
