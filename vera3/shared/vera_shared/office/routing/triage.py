"""E5 background-only adapter; never call from synchronous routing."""
from dataclasses import dataclass
from typing import Literal, Protocol

from vera_shared.office.ports.model_gateway import (
    Completed,
    Completion,
    Failed,
    ModelGateway,
    QuotaWait,
)

from .policy import TriageAdvice


@dataclass(frozen=True)
class TriageWork:
    task_id: str
    offer_epoch: int
    allowed_candidates: tuple[str, ...]
    model: str
    task_type: str
    routing_context: str
    accepted: bool = False
    live_lease: bool = False


class TriageInbox(Protocol):
    async def record_before_accept(self, task_id: str, advice: TriageAdvice) -> bool:
        """Atomically reject stale-epoch, leased, accepted or already-applied advice."""
        ...


TriageResult = Literal[
    "recorded", "stale", "no_candidates", "not_subscription", "quota_wait", "failed",
    "invalid_output",
]


async def suggest(
    work: TriageWork, gateway: ModelGateway, inbox: TriageInbox,
) -> TriageResult:
    """One background subscription request, no retries or paid fallback.

    The persistence adapter owns the final compare-and-set, because an accept
    or a reoffer can occur while the model is running.
    """
    if work.accepted or work.live_lease:
        return "stale"
    if not work.allowed_candidates:
        return "no_candidates"
    matching = [item for item in await gateway.catalog() if item.model == work.model]
    if len(matching) != 1 or not matching[0].subscription or "batch" not in matching[0].lanes:
        return "not_subscription"
    reply = await gateway.complete(work.model, Completion(
        request={
            "task_type": work.task_type,
            # Policy adapter supplies a redacted, model-authorized summary.
            "routing_context": work.routing_context,
            "candidates": list(work.allowed_candidates),
        },
        priority="batch",
        deadline_s=60,
        json_schema={
            "type": "object",
            "properties": {"executor_id": {"type": "string",
                                           "enum": list(work.allowed_candidates)}},
            "required": ["executor_id"],
            "additionalProperties": False,
        },
        label="office-triage",
    ))
    if isinstance(reply, QuotaWait):
        return "quota_wait"
    if isinstance(reply, Failed):
        return "failed"
    if not isinstance(reply, Completed) or reply.model != work.model:
        return "invalid_output"
    if not isinstance(reply.output, dict) or set(reply.output) != {"executor_id"}:
        return "invalid_output"
    executor_id = reply.output["executor_id"]
    if not isinstance(executor_id, str) or executor_id not in work.allowed_candidates:
        return "invalid_output"
    advice = TriageAdvice(work.offer_epoch, executor_id)
    return "recorded" if await inbox.record_before_accept(work.task_id, advice) else "stale"
