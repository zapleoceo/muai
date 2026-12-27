"""Inbox operations provided by the application that assembles Dispatcher."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Protocol

from vera_shared.inbox.contracts import DispatcherReceipt, Row

type DecisionAgent = Callable[[Row, float], Awaitable[Row]]
type DeliverOne = Callable[[], Awaitable[bool]]


class ProcessEvent(Protocol):
    # The keyword is part of the callable contract. A protocol has no implementation that uses it.
    def __call__(self, ticket: Row, *, agent: DecisionAgent,
                 target_s: float) -> Coroutine[Any, Any, DispatcherReceipt | None]: ...  # noqa: F841


@dataclass(frozen=True)
class InboxRuntime:
    process_event: ProcessEvent
    deliver_one: DeliverOne
