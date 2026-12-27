"""`POST /context/event` Веры (V1) под дедлайном 1,5 с; срыв = работаем без контекста."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

BEFORE = 8
DEADLINE_MS = 1500
# Сеть и сериализация сверх бюджета brain-search: он сам режет свою работу по budget_ms.
NETWORK_SLACK_S = 0.2


@dataclass(frozen=True)
class ContextResult:
    context: dict[str, Any] | None
    outcome: str  # ok | degraded | timeout | error


class ContextClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, secret: str) -> None:
        self._http = http
        self._url = base_url.rstrip("/") + "/context/event"
        self._secret = secret

    async def event(self, event_id: int, budget_ms: int) -> ContextResult:
        budget_ms = max(100, min(DEADLINE_MS, budget_ms))
        try:
            r = await self._http.post(
                self._url,
                json={"event_id": event_id, "before": BEFORE, "budget_ms": budget_ms},
                headers={"X-Internal-Secret": self._secret},
                timeout=budget_ms / 1000 + NETWORK_SLACK_S,
            )
        except httpx.TimeoutException:
            return ContextResult(None, "timeout")
        except httpx.HTTPError as e:
            log.warning("context event=%s failed: %s", event_id, type(e).__name__)
            return ContextResult(None, "error")
        if r.status_code != 200:
            log.warning("context event=%s HTTP %s", event_id, r.status_code)
            return ContextResult(None, "error")
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("thread", []), list):
            log.warning("context event=%s: unexpected response shape", event_id)
            return ContextResult(None, "error")
        return ContextResult(data, "degraded" if data.get("degraded") else "ok")
