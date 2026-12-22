"""Private subscription identity and per-window quota snapshots."""
from __future__ import annotations

import re
from datetime import UTC, datetime

from vera_shared.redact_view import redact_view


def subscription_email(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    email = value.strip()
    if (len(email) > 128 or not re.fullmatch(r"[\w.+%'-]{1,64}@[\w-]+(?:\.[\w-]+)+", email)
            or email.lower().startswith(("sk-", "ghp_", "xoxb-", "github_pat_"))
            or redact_view(email) != email):
        return None
    return email


def _when(value):
    try:
        at = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return datetime.min
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def quota_windows(raw: list[dict]) -> list[dict]:
    """Collapse aliases before accounting. Other provider-specific windows remain independent."""
    best = {}
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("window"), str):
            continue
        label = item["window"]
        window = "week" if label.strip().casefold() in ("week", "7d") else label
        rank = (_when(item.get("measured_at")), item.get("percent_used") is not None, label == window)
        if window not in best or rank > best[window][0]:
            best[window] = rank, {**item, "window": window}
    return [item for _, item in best.values()]
