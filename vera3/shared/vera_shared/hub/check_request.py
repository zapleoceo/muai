"""Short-lived proof for one console-initiated health check on the internal Hub."""
from __future__ import annotations

import hmac

from vera_shared.hub.secrets import hub_key


def check_signature(uid: int, timestamp: int) -> str:
    payload = f"hub-health-v1:{uid}:{timestamp}".encode()
    return hmac.digest(hub_key().encode(), payload, "sha256").hex()
