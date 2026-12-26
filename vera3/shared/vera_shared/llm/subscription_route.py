"""A request for named subscription models only, and the proof that a subscription gave the answer."""
from __future__ import annotations

from typing import Any

PROVIDERS = ("claude-sub", "codex-sub")
TIER = "subscription"
UNAVAILABLE = "subscription_only_unavailable"  # the Broker has no allowed step left, nothing was sent
# Extra providers whose verdict is taken in one queue only. It does not widen PROVIDERS, so only_these ignores it.
QUEUE_EXTRA_PROVIDERS: dict[str, tuple[str, ...]] = {"agent.office.qa": ("opencode-sub",)}


def only_these(models: tuple[str, ...]) -> dict[str, Any]:
    """Broker fields that let a job run on these subscription models and on nothing else.

    The Broker checks them on admission and before every start of the job. An older one refuses the request."""
    if not models or any(not m.startswith(tuple(f"{p}/" for p in PROVIDERS)) for m in models):
        raise ValueError("Only subscription models can be named")
    return {"key_tier": TIER, "subscription_models": list(models)}


def _full(provider: str, model: str) -> str:
    return model if model.startswith(f"{provider}/") else f"{provider}/{model}"


def served_in(body: dict[str, Any], queue: str, models: tuple[str, ...]) -> bool:
    """One of these models gave the answer. A subscription may leave out the served model, another name is a no."""
    try:
        route = served_by(body, queue)
        names = [route["model_selected"], body.get("model"), route["model_served"]]
        found = {_full(route["provider"], name) for name in names if name}
    except (ValueError, TypeError, AttributeError):
        return False
    return body.get("provider") == route["provider"] and len(found) == 1 and found <= set(models)


def served_by(body: dict[str, Any], queue: str) -> dict[str, Any]:
    """The route of a finished job. Raises ValueError unless a subscription of this queue answered."""
    route = body.get("route") or {}
    chosen = route.get("chosen") or {}
    provider, selected, served = chosen.get("provider"), chosen.get("model"), body.get("model_served")
    allowed = PROVIDERS + QUEUE_EXTRA_PROVIDERS.get(queue, ())
    if route.get("queue") != queue or provider not in allowed or type(route.get("version")) is not int:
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
