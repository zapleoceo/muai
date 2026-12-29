"""Server roles of the department engine. A role builds a request and decides on the answer.

The engine owns the rest: it stores the exact request before the POST, finds the same Broker job after a restart,
polls it, keeps the answer and the spend of the turn, and repeats a step that failed.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from dashboard.console.department import routing, store
from dashboard.console.studio_team import state as st

Row = dict[str, Any]


@dataclass(frozen=True)
class Request:
    """One model turn. The Broker never sees `memo`.

    The engine puts the agent instruction (saved text and version from the registry) before the first system
    message. The role supplies only project rules, protocol and data; a copy of the instruction is refused.
    `memo` replaces `row["memo"]`, an empty one keeps what is there.
    `models` limits this turn to these subscription models of the role's queue.
    """

    messages: list[Row]
    options: Row = field(default_factory=dict)  # Broker fields: max_tokens, temperature, response_format, no_shell
    memo: Row = field(default_factory=dict)
    models: tuple[str, ...] = ()


@dataclass(frozen=True)
class Answer:
    text: str
    job: Row  # full Broker reply: route, model_served, provider, tokens


@dataclass(frozen=True)
class Done:
    """The event is finished. `effect` runs in the same transaction as the final state, so exactly once.

    Write through the open transaction (`st.put`, `st._use()`), without network calls. If it raises, nothing is
    written, the answer is kept and `apply` runs again later without a model call. `row["failures"]` and
    `row["error"]` show the repeats and the reason.
    """

    answer: str
    effect: Callable[[], Awaitable[object]] | None = None


@dataclass(frozen=True)
class Fail:
    """The event ends as `failed` with this reason, without a new model call. `effect` works as in `Done`."""

    reason: str
    effect: Callable[[], Awaitable[object]] | None = None


@dataclass(frozen=True)
class Again:
    """Ask the model again with a new request.

    Without `memo` the answer is unusable or outdated: `row["correction"]` gives `prepare` the reason, the repeat
    counts as a failure and waits for a pause. With `memo` it is the normal next turn: `prepare` runs at once and
    sees the value in `row["memo"]`. Any given value replaces the previous one, {} included.
    """

    reason: str
    memo: Row | None = None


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
    prepare: Callable[[Row], Awaitable[Request | Done | Fail | Wait]]
    apply: Callable[[Row, Answer], Awaitable[Done | Fail | Again | Wait]]  # may repeat: put every write into `effect`
    enabled: Callable[[], bool] = lambda: True  # off: the engine leaves the role's events in the queue
    takes: Callable[[Row], bool] = lambda _row: True  # False: this saved event stays untouched, whatever its state
    intake: Callable[[], Awaitable[object]] | None = None  # called on every tick to `enqueue` new work
    # "subscription": subscription steps, then free keys (`no_paid`). "free": the Broker uses free keys only.
    # "subscription_only": the Broker may start only `models`, otherwise the event waits.
    # There is no value for paid runs. The Broker has to confirm the ban, see docs/ai-department.md.
    billing: Literal["subscription", "subscription_only", "free"] = "subscription"
    models: tuple[str, ...] = ()  # exact ids for "subscription_only", as in the Broker catalogue
    # True: requests, replies and `memo` are erased together with the final state. Model, spend and outcome stay,
    # so the role puts no personal data into the texts of `Done`, `Fail`, `Again` and `Wait`.
    private: bool = False
    # The subscriptions are out of quota, the text says until when. `Done` or `Fail` ends the event, anything else
    # leaves it waiting.
    on_quota: Callable[[Row, str], Awaitable[Done | Fail | Wait | None]] | None = None


ROLES: dict[str, Role] = {}


def register(role: Role) -> Role:
    if (role.billing == "subscription_only") != bool(role.models):
        raise ValueError(f"Role {role.id}: subscription_only and the list of models go together")
    if ROLES.setdefault(role.id, role) is not role:
        raise ValueError(f"Role {role.id} is already registered")
    return role


async def enqueue(role: str, source: str, kind: str, external_id: str, payload: Row, *,
                  priority: str = "batch", rank: int = store.RANK) -> Row:
    """Add one event to the role. It ends as `done`, `failed` or `cancelled`; the reason is in `row["error"]`. Joins the caller's `st.atomic()`; a repeated external id returns the first receipt.

    The payload is available to the role as `row["data"]["payload"]`. `priority` is the Broker lane. Events of one
    role start by `rank` (0 is the most urgent), then by age.
    """
    target = ROLES[role]
    async with st.atomic():
        row, fresh = await routing.receive(source, kind, external_id, {"payload": payload}, priority)
        if not fresh:
            return row
        row |= {"agent": role, "role": role, "rank": rank, **({"private": True} if target.private else {})}
        return await routing.record(row, "queued", "route", target.title)
