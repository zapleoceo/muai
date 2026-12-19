"""The hub's view of the owner's Telegram: five tools for Duet and DOT, nothing else.

No direct send, no rules, no `as_owner`: a message goes out only after the owner presses
Send in Vera's bot. `telegram_send_prepare` needs a request_id, so a retry returns the
first pending send instead of pinging the owner again.
"""
from __future__ import annotations

import os
from typing import Any

import httpx
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from vera_shared import telegram_duet as duet

from vera_mcp.auth import REALM_SCOPE_KEY, client_of
from vera_mcp.hub_delegate import HUB_AGENT_HEADER
from vera_mcp.telegram_tools import (
    Cursor,
    MessageId,
    Offset,
    Page,
    Peer,
    PendingId,
    Query,
    RequestId,
    Text,
    _reason,
    userbot_client,
)

TOOLS = ("telegram_chats", "telegram_history", "telegram_search", "telegram_send_prepare",
         "telegram_send_status")


async def _call(ctx: Context, operation: str, **body: Any) -> dict[str, Any]:
    scope = ctx.request_context.request.scope
    agent = client_of(ctx).removeprefix("hub/")
    if (scope.get(REALM_SCOPE_KEY) != duet.HUB_REALM or agent not in duet.HUB_AGENTS
            or operation not in duet.HUB_OPERATIONS):
        raise PermissionError("Telegram permission required")
    try:
        async with userbot_client() as client:
            result = await client.post(f"/hub/{operation}", json=body, headers={
                "X-Internal-Secret": os.environ.get("INTERNAL_SECRET", ""),
                HUB_AGENT_HEADER.decode(): agent})
    except httpx.RequestError:
        raise RuntimeError("Telegram unavailable; check history before retrying a send") from None
    if result.status_code != 200:
        # A reason code only, never message content.
        raise ToolError(f"Telegram operation declined: {_reason(result)} "
                        f"(HTTP {result.status_code})")
    return result.json()


async def telegram_chats(ctx: Context, limit: Page = 30, after_chat_id: Peer | None = None,
                         query: Query | None = None, cursor: Cursor | None = None) -> dict[str, Any]:
    """List live dialogs. On partial, even if empty, repeat the query with next_cursor as cursor
    and omit after_chat_id. On restart discard the cursor. Live order can change between pages."""
    return await _call(ctx, "chats", limit=limit, after_chat_id=after_chat_id, query=query,
                       cursor=cursor)


async def telegram_history(ctx: Context, chat_id: Peer, limit: Page = 30,
                           before_id: Offset = 0) -> dict[str, Any]:
    """Read messages in an existing dialog, newest first. Use next_before_id to continue."""
    return await _call(ctx, "history", chat_id=chat_id, limit=limit, before_id=before_id)


async def telegram_search(ctx: Context, query: Query, chat_id: Peer | None = None,
                          limit: Page = 30, cursor: Cursor | None = None) -> dict[str, Any]:
    """Search one or all owner dialogs. On partial, even if empty, pass next_cursor as cursor
    with the same query and chat_id. On restart start over. Live results are not a snapshot."""
    return await _call(ctx, "search", query=query, chat_id=chat_id, limit=limit, cursor=cursor)


async def telegram_send_prepare(ctx: Context, chat_id: Peer, text: Text, request_id: RequestId,
                                reply_to: MessageId | None = None) -> dict[str, Any]:
    """Ask the owner to send a message as him. Sends nothing by itself: Vera's Telegram bot shows the owner the recipient and text with Send / Cancel buttons, and the server sends only after he presses Send (within 10 minutes). request_id: a new unique id (8-64 of A-Z a-z 0-9 _ . : -) per message; retrying with the same request_id returns the first pending_id and never asks the owner twice. Returns pending_id; check telegram_send_status."""
    return await _call(ctx, "prepare", chat_id=chat_id, text=text, reply_to=reply_to,
                       request_id=request_id)


async def telegram_send_status(ctx: Context, pending_id: PendingId) -> dict[str, Any]:
    """Status of a prepared send (pending_id): pending, approved, sending, sent (with message_id), cancelled, expired, failed, rejected, revoked, or unknown (check telegram_history before sending again)."""
    return await _call(ctx, "status", pending_id=pending_id)


def register_telegram_hub_tools(server: Any) -> None:
    for tool in (telegram_chats, telegram_history, telegram_search, telegram_send_status):
        server.tool(annotations=ToolAnnotations(readOnlyHint=True))(tool)
    server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                            idempotentHint=True))(telegram_send_prepare)
