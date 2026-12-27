"""Deterministic inbox routes and their shared decision deadline."""
from __future__ import annotations

from dataclasses import dataclass

from vera_shared.inbox.sla import DECISION_SLA_MS


@dataclass(frozen=True)
class RuleHit:
    reaction: str
    rule: str


# Decisions that say nothing about the input: it is triaged again later.
MODEL_OUTAGE = "rule:model_unavailable"
CONTEXT_OUTAGE = "rule:context_unavailable"
OUTAGES = frozenset({MODEL_OUTAGE, CONTEXT_OUTAGE})
# The first model was not sure. The second one was not sure either, or there is no second one.
LOW_CONFIDENCE = "rule:low_confidence"
# The first model was not sure and the second one did not answer: worth asking again later.
SECOND_OUTAGE = "rule:second_unavailable"
# Work that lives in Jira: no cards of the Office and no Telegram questions to the owner.
JIRA_ONLY = frozenset({"itstep", "sinos"})
PRIVATE_PROJECT = "personal"
NO_TEXT = "rule:no_text"
TRANSACTION_RULE = RuleHit("to_finance", "transaction")
SKIP = {"work": "Рабочий контекст IT STEP · Jira", "memory": "Информация без открытого поручения",
        "noise": "Нет полезного действия · реклама, массовое уведомление или шум"}
# Эти профили всегда ведёт исполнитель: код и деньги диспетчер сам не закрывает.
HANDOVER = ("tech", "finance")


def sla_state(decision_ms: int, breach: str | None) -> str:
    if breach in ("breach_model", "breach_queue"):
        return breach
    return "in_time" if decision_ms <= DECISION_SLA_MS else "late"
