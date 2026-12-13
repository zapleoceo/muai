"""Only the dedicated Telegram MCP server registers these five tools."""
from __future__ import annotations

from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from pydantic import Field
from vera_shared import telegram_duet as duet

from vera_mcp.auth import REALM_SCOPE_KEY, bearer_of, client_of

Page = Annotated[int, Field(ge=1, le=50)]
Offset = Annotated[int, Field(ge=0, le=2_147_483_647)]
Peer = Annotated[int, Field(ge=-(2**63), le=2**63 - 1)]
Query = Annotated[str, Field(min_length=1, max_length=256)]
Text = Annotated[str, Field(min_length=1, max_length=4000)]
MessageId = Annotated[int, Field(ge=1, le=2_147_483_647)]
ConfirmId = Annotated[str, Field(min_length=16, max_length=128)]
USERBOT = "http://ingestor-telegram:8000"
DUET_SCOPES_KEY = "telegram_grant_scopes"


def userbot_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=USERBOT, timeout=30, follow_redirects=False, trust_env=False)


async def _call(ctx: Context, operation: str, **body: Any) -> dict[str, Any]:
    scope = ctx.request_context.request.scope
    if (scope.get(REALM_SCOPE_KEY) != duet.TELEGRAM or client_of(ctx) != duet.ACTOR
            or duet.OPERATIONS[operation] not in scope.get(DUET_SCOPES_KEY, ())):
        raise PermissionError("Telegram permission required")
    token = bearer_of(scope.get("headers", []))
    if not token:
        raise PermissionError("Telegram authorization required")
    try:
        async with userbot_client() as client:
            result = await client.post(f"/duet/{operation}", json=body,
                                       headers={"Authorization": f"Bearer {token}"})
    except httpx.RequestError:
        raise RuntimeError("Telegram unavailable; check history before retrying a send") from None
    if result.status_code != 200:
        raise RuntimeError(f"Telegram operation declined (HTTP {result.status_code})")
    return result.json()


async def telegram_chats(ctx: Context, limit: Page = 30, after_chat_id: Peer | None = None,
                         query: Query | None = None) -> dict[str, Any]:
    """List the owner's Telegram dialogs. Pass next_chat_id as the next cursor."""
    return await _call(ctx, "chats", limit=limit, after_chat_id=after_chat_id, query=query)


async def telegram_history(ctx: Context, chat_id: Peer, limit: Page = 30,
                           before_id: Offset = 0) -> dict[str, Any]:
    """Read messages in an existing dialog, newest first. Use next_before_id to continue."""
    return await _call(ctx, "history", chat_id=chat_id, limit=limit, before_id=before_id)


async def telegram_search(ctx: Context, query: Query, chat_id: Peer | None = None,
                          limit: Page = 30) -> dict[str, Any]:
    """Search Telegram messages in one existing dialog or across the owner's dialogs."""
    return await _call(ctx, "search", query=query, chat_id=chat_id, limit=limit)


async def telegram_send_prepare(ctx: Context, chat_id: Peer, text: Text,
                                reply_to: MessageId | None = None) -> dict[str, Any]:
    """Step 1 of 2, sends nothing: returns a preview (recipient name and text) and a one-time confirm_id valid for 10 minutes. Show the preview to the owner word for word and wait for their explicit "yes" in this chat."""
    return await _call(ctx, "prepare", chat_id=chat_id, text=text, reply_to=reply_to)


async def telegram_send_confirm(ctx: Context, confirm_id: ConfirmId, chat_id: Peer, text: Text,
                                reply_to: MessageId | None = None) -> dict[str, Any]:
    """Step 2 of 2: call ONLY after the owner explicitly approved the exact preview in this chat. Pass the same chat_id, text and reply_to as in the preview; any change, a reused or expired confirm_id is refused. If the result is unknown, check telegram_history instead of retrying."""
    return await _call(ctx, "send", confirm_id=confirm_id, chat_id=chat_id, text=text,
                       reply_to=reply_to)


def register_telegram_tools(server: Any) -> None:
    for tool in (telegram_chats, telegram_history, telegram_search):
        server.tool(annotations=ToolAnnotations(readOnlyHint=True))(tool)
    server.tool(annotations=ToolAnnotations(readOnlyHint=True))(telegram_send_prepare)
    server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                            idempotentHint=False))(telegram_send_confirm)
