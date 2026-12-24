"""The dispatcher's own decision code inside the Pult, for the time when the separate service does not answer.

Imported lazily: server_dispatcher itself imports this package."""
from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable

import httpx
from server_dispatcher.context_client import ContextClient
from server_dispatcher.decide import Ports
from server_dispatcher.live import decide_row
from server_dispatcher.owner_rules import load_owner_rules
from server_dispatcher.queue_client import MAX_TOKENS, QueueResult
from server_dispatcher.verdict import RESPONSE_FORMAT
from vera_shared.inbox.project_rules import load_project_rules
from vera_shared.llm.client import LLMJobPending, chat_async

from dashboard.console.inbox.policy import Row

CAPABILITY = "chat:fast"
RESERVE_S = 0.3


class FreeRoute:
    """The free model route as a queue of the dispatcher. The answer never outlives the lease of the job."""

    queue = CAPABILITY

    def __init__(self, until: float) -> None:
        self._until = until

    async def readiness_error(self) -> str | None:
        return None

    async def ask(self, messages: list[dict[str, str]], deadline_s: float, _idem_key: str, /) -> QueueResult:
        started = time.monotonic()
        left = min(deadline_s, self._until - started)
        if left <= 0:
            return QueueResult("timeout", 0, error_kind="deadline")
        text, meta, fault = "", {}, None
        try:
            async with asyncio.timeout(left):
                text, meta = await chat_async(
                    messages, capability=CAPABILITY, response_format=RESPONSE_FORMAT, max_tokens=MAX_TOKENS,
                    temperature=0, workflow="server-dispatcher", agent="dispatcher", poll_deadline_s=left,
                    free_only=True, interactive=True)
        except (TimeoutError, LLMJobPending):
            fault = "timeout", "deadline"
        except Exception as exc:  # noqa: BLE001 - any refusal means a later recheck, the text stays out of the log
            fault = "error", type(exc).__name__
        spent = int((time.monotonic() - started) * 1000)
        if fault:
            return QueueResult(fault[0], spent, error_kind=fault[1])
        return QueueResult("ok", spent, text=text, route={"queue": CAPABILITY, "chosen": {
            "provider": meta.get("provider"), "model": meta.get("model")}})


def pult_agent(ticket: Row) -> Callable[[Row, float], Awaitable[Row]]:
    async def agent(row: Row, budget: float) -> Row:
        async with httpx.AsyncClient() as search:
            ports = Ports(
                context=ContextClient(search, os.environ.get("SEARCH_URL", ""), os.environ.get("INTERNAL_SECRET", "")),
                queue=FreeRoute(time.monotonic() + budget - RESERVE_S),
                owner_rules=load_owner_rules, project_rules=load_project_rules)
            result, _ = await decide_row(ports, ticket, row, budget)
            return result

    return agent
