"""Temporary measurement: does ChatGPT send `openai/session` when `dot` signs in to the Office.

Only a record. No right and no decision reads it. Remove with docs/office-lease-identity.md, «Замер openai/session».
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import hmac
import logging
import os
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.timeutil import utc_naive_now

from vera_mcp.auth import client_of

log = logging.getLogger(__name__)
Tool = Callable[..., Awaitable[Any]]
PRINCIPAL = "dot"
PROBE_KIND = "openai_session_probe"
META_KEY = "openai/session"
WRITE_TIMEOUT_S = 3.0  # The sign-in waits for this write: a busy table or pool must not hold it longer.


def _mark(value: Any) -> str | None:
    """A short salted print. The conversation id itself is never stored or logged."""
    salt = os.environ.get("ROOM_OAUTH_KEY", "")
    if not salt or not isinstance(value, str) or not value:
        return None
    return hmac.new(salt.encode(), f"{PROBE_KIND}:{value}".encode(), hashlib.sha256).hexdigest()[:12]


async def _record(ctx: Any, tool: str, session: str | None, outcome: str) -> None:
    try:
        meta = ctx.request_context.meta
        value = meta.get(META_KEY) if isinstance(meta, Mapping) else None
        agent = ctx.request_context.request.headers.get("user-agent", "")
        body = {"at": utc_naive_now().isoformat(), "tool": tool, "session": session, "outcome": outcome,
                "present": bool(value), "mark": _mark(value), "codex": "codex" in agent.lower()}
        async with asyncio.timeout(WRITE_TIMEOUT_S), get_session() as s:
            s.add(ConsoleStudioItemRow(kind=PROBE_KIND, id=uuid.uuid4().hex, body=body))
            await s.commit()
    except Exception as exc:  # noqa: BLE001 — a lost measurement must not refuse a sign-in
        log.warning("openai/session probe not recorded: %s", type(exc).__name__)


def _outcome(exc: Exception) -> str:
    """ToolError carries the refusal text, which starts with its code. Any other text stays out of the record."""
    code = str(exc).partition(":")[0] if isinstance(exc, ToolError) else ""
    return code if code.isidentifier() else type(exc).__name__


def session_probe(tool: Tool) -> Tool:
    """Wrap a sign-in tool outside its refusal wrapper. The answer and the refusal pass through unchanged."""
    @functools.wraps(tool)
    async def probed(ctx: Any, *args: Any, **kwargs: Any) -> Any:
        if client_of(ctx) != PRINCIPAL:
            return await tool(ctx, *args, **kwargs)
        try:
            result = await tool(ctx, *args, **kwargs)
        except Exception as exc:
            await _record(ctx, tool.__name__, kwargs.get("session"), _outcome(exc))
            raise
        await _record(ctx, tool.__name__, kwargs.get("session"), "ok")
        return result
    return probed
