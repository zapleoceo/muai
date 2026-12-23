"""Proof that a Broker queue has only subscription steps and that a subscription gave the answer."""
from __future__ import annotations

from typing import Any

PROVIDERS = ("claude-sub", "codex-sub")


def only_subscriptions(detail: Any, queue: str) -> bool:
    """The active version of the queue, as the Broker describes it, has no other step. Anything unclear is a no."""
    if not isinstance(detail, dict) or detail.get("name") != queue or type(detail.get("active_version")) is not int:
        return False
    versions = detail.get("versions")
    active = [v for v in versions if isinstance(v, dict) and v.get("version") == detail["active_version"]
              ] if isinstance(versions, list) else []
    steps = active[0].get("steps") if len(active) == 1 else None
    return (isinstance(steps, list) and bool(steps)
            and all(isinstance(s, dict) and s.get("provider") in PROVIDERS for s in steps))


def served_by(body: dict[str, Any], queue: str) -> dict[str, Any]:
    """The route of a finished job. Raises ValueError unless a subscription of this queue answered."""
    route = body.get("route") or {}
    chosen = route.get("chosen") or {}
    provider, selected, served = chosen.get("provider"), chosen.get("model"), body.get("model_served")
    if route.get("queue") != queue or provider not in PROVIDERS or type(route.get("version")) is not int:
        raise ValueError("unverified model")
    if served is None:
        # Some subscription adapters report the selected route without a served-model field.
        if (not isinstance(selected, str) or not selected.strip() or body.get("model") != selected
                or body.get("provider") != provider):
            raise ValueError("unverified model")
    elif not isinstance(served, str) or not served.strip():
        raise ValueError("unverified model")
    return {"model_served": served, "model_selected": selected, "provider": provider, "queue": queue,
            "version": route["version"]}
