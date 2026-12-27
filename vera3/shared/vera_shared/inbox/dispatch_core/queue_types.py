"""Model queue result and request limit shared by the two decision routes."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# A ceiling, not an expectation. A verdict with a ready result of 600 characters does not fit into 400 tokens,
# and a cut JSON is worthless.
MAX_TOKENS = 1000


@dataclass(frozen=True)
class QueueResult:
    outcome: str
    ms: int
    text: str = ""
    error_kind: str | None = None
    route: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    served_model: str | None = None

    @property
    def chosen(self) -> dict[str, Any]:
        value = self.route.get("chosen")
        return value if isinstance(value, dict) else {}

    @property
    def refused(self) -> bool:
        return self.outcome in ("refused_policy", "refused_budget")
