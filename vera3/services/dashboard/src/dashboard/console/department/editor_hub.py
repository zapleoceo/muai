"""The editor's own client of the MCP Hub. The Hub checks its token and rights on every call."""
from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import HTTPException

from dashboard.console import outbound

_HUB = "http://mcp-hub:8000/hub/mcp"
_DECLINED = "Telegram operation declined: "  # vera_mcp.telegram_hub_tools: a definite answer of the adapter
_INVALID_PARAMS = -32602  # the Hub knows no such tool for this agent


class Refused(HTTPException):
    """A definite refusal: this call has done nothing. Any other error leaves the outcome unknown."""

    def __init__(self, reason: str) -> None:
        super().__init__(503, f"Отправка не принята ({reason})")


def _refusal(envelope: dict[str, Any], result: dict[str, Any]) -> str | None:
    if (envelope.get("error") or {}).get("code") == _INVALID_PARAMS:
        return "нет права на Telegram в Хабе"
    texts = [str(part.get("text")) for part in result.get("content") or () if isinstance(part, dict)]
    return next((text.partition(_DECLINED)[2][:120] for text in texts if _DECLINED in text), None)


async def call(tool: str, **arguments: Any) -> dict[str, Any]:
    token = os.getenv("EDITOR_HUB_TOKEN", "").strip()
    if not token:
        raise Refused("ключ редактора для Хаба не выдан")
    async with outbound.watch("editor hub call failed", tool=tool):
        async with httpx.AsyncClient(timeout=httpx.Timeout(40, connect=3), trust_env=False) as client:
            reply = await client.post(_HUB, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": f"personal__telegram__{tool}", "arguments": arguments}})
        if 400 <= reply.status_code < 500:
            raise Refused(f"Хаб ответил {reply.status_code}")
        try:
            envelope = reply.raise_for_status().json()
            result = envelope.get("result") or {}
            reason, data = _refusal(envelope, result), result.get("structuredContent")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise HTTPException(502, "Хаб не подтвердил операцию") from exc
        if reason:
            raise Refused(reason)
        if result.get("isError") or not isinstance(data, dict):
            raise HTTPException(502, "Хаб не подтвердил операцию")
        return data
