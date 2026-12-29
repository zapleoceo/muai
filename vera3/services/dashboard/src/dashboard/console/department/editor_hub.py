"""The editor's way to the owner's Telegram: the connector of the Hub, by the internal path of the server.

No key of its own. The userbot checks INTERNAL_SECRET, the switch of the connector and the editor's operations
on every call.
"""
from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import HTTPException
from vera_shared import telegram_duet as duet

from dashboard.console import outbound

_OPERATIONS = {"telegram_upload_part": "upload_part", "telegram_send_prepare": "prepare",
               "telegram_send_status": "status"}


class Refused(HTTPException):
    """A definite refusal: this call has done nothing. Any other error leaves the outcome unknown."""

    def __init__(self, reason: str) -> None:
        super().__init__(503, f"Отправка не принята ({reason})")


def userbot_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=os.getenv("TELEGRAM_TOOLS_URL", "http://ingestor-telegram:8000"),
                             timeout=httpx.Timeout(40, connect=3), trust_env=False)


async def call(tool: str, **arguments: Any) -> dict[str, Any]:
    async with outbound.watch("editor telegram call failed", tool=tool):
        async with userbot_client() as client:
            reply = await client.post(f"/hub/{_OPERATIONS[tool]}", json=arguments, headers={
                "X-Internal-Secret": os.environ.get("INTERNAL_SECRET", ""), "X-Vera-Hub-Agent": duet.EDITOR})
        try:
            data = reply.json()
        except ValueError:
            data = None
        if reply.status_code == 200 and isinstance(data, dict):
            return data
        # The adapter names the reason of every refusal. An answer without it leaves the outcome unknown.
        if isinstance(data, dict) and isinstance(data.get("detail"), str):
            raise Refused(data["detail"][:120])
        raise HTTPException(502, "Telegram не подтвердил операцию")
