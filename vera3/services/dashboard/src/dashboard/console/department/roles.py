"""Server roles of the department engine. A role builds a request and decides on the answer.

The engine owns the rest: it stores the exact request before the POST, finds the same Broker job after a restart,
polls it, keeps the answer and the spend of the turn, and repeats a step that failed.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from dashboard.console.department import routing
from dashboard.console.studio_team import state as st

Row = dict[str, Any]


@dataclass(frozen=True)
class Request:
    """One model turn. `memo` returns to `apply` in `row["memo"]`, the Broker never sees it."""

    messages: list[Row]
    options: Row = field(default_factory=dict)  # Broker fields: max_tokens, temperature, response_format, no_shell
    memo: Row = field(default_factory=dict)


@dataclass(frozen=True)
class Answer:
    text: str
    job: Row  # full Broker reply: route, model_served, provider, tokens


@dataclass(frozen=True)
class Done:
    """The event is finished. `effect` runs in the same transaction as the final state, so exactly once.

    Write through the open transaction (`st.put`, `st._use()`), without network calls.
    """

    answer: str
    effect: Callable[[], Awaitable[object]] | None = None


@dataclass(frozen=True)
class Again:
    """The answer is unusable or outdated: build a new request and ask the model again."""

    reason: str


@dataclass(frozen=True)
class Wait:
    """Not now. The same step runs again after `seconds`, a received answer is kept."""

    reason: str
    seconds: int = 60


@dataclass(frozen=True)
class Role:
    id: str  # agent id in `vera_shared.llm.agent_registry`, its instruction and version come from there
    title: str
    queue: str  # Broker queue; its chain of models is edited in the settings
    prepare: Callable[[Row], Awaitable[Request | Done | Wait]]
    apply: Callable[[Row, Answer], Awaitable[Done | Again | Wait]]  # may repeat: put every write into `Done.effect`
    enabled: Callable[[], bool] = lambda: True  # off: the engine leaves the role's events in the queue
    intake: Callable[[], Awaitable[object]] | None = None  # called on every tick to `enqueue` new work


ROLES: dict[str, Role] = {}


def register(role: Role) -> Role:
    if ROLES.setdefault(role.id, role) is not role:
        raise ValueError(f"Role {role.id} is already registered")
    return role


async def enqueue(role: str, source: str, kind: str, external_id: str, payload: Row, *,
                  priority: str = "batch") -> Row:
    """Add one event to the role. Joins the caller's `st.atomic()`; a repeated external id returns the first receipt.

    The payload is available to the role as `row["data"]["payload"]`.
    """
    target = ROLES[role]
    async with st.atomic():
        row, fresh = await routing.receive(source, kind, external_id, {"payload": payload}, priority)
        if not fresh:
            return row
        return await routing.record({**row, "agent": role, "role": role, "duty": None}, "queued", "route", target.title)
