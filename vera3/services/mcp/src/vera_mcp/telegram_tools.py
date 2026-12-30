"""Only the dedicated Telegram MCP server registers these six tools."""
from __future__ import annotations

from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from vera_shared import telegram_duet as duet

from vera_mcp.auth import REALM_SCOPE_KEY, bearer_of, client_of

Page = Annotated[int, Field(ge=1, le=50)]
Offset = Annotated[int, Field(ge=0, le=2_147_483_647)]
Peer = Annotated[int, Field(ge=-(2**63), le=2**63 - 1)]
Query = Annotated[str, Field(min_length=1, max_length=256)]
Cursor = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Text = Annotated[str, Field(min_length=1, max_length=3500)]
DirectText = Annotated[str, Field(min_length=1, max_length=4096)]
RequestId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{8,64}$")]
DIRECT_HINT = ("Direct sending is not granted; use telegram_send_prepare so the owner "
               "confirms the message in Vera's bot")
MessageId = Annotated[int, Field(ge=1, le=2_147_483_647)]
TaskId = Annotated[str, Field(min_length=1, max_length=128)]
PendingId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
USERBOT = "http://ingestor-telegram:8000"
DUET_SCOPES_KEY = "telegram_grant_scopes"


def userbot_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=USERBOT, timeout=30, follow_redirects=False, trust_env=False)


async def _call(ctx: Context, operation: str, **body: Any) -> dict[str, Any]:
    scope = ctx.request_context.request.scope
    if (scope.get(REALM_SCOPE_KEY) != duet.TELEGRAM or client_of(ctx) != duet.ACTOR
            or duet.OPERATIONS[operation] not in scope.get(DUET_SCOPES_KEY, ())):
        if operation == "send_direct":
            raise ToolError(DIRECT_HINT)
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
    if result.status_code == 403 and operation == "send_direct":
        raise ToolError(DIRECT_HINT)
    if result.status_code == 429 and operation == "send_direct":
        raise ToolError(f"Direct send limit reached ({_reason(result)}); wait, or use "
                        "telegram_send_prepare for the owner to confirm")
    if result.status_code != 200:
        # mcp 2.x shows the client the text of a ToolError only; the reason is a code, never content.
        raise ToolError(f"Telegram operation declined: {_reason(result)} "
                        f"(HTTP {result.status_code})")
    return result.json()


def _reason(result: httpx.Response) -> str:
    """The userbot's reason code only; it never carries message content."""
    try:
        detail = result.json().get("detail")
    except ValueError:
        return "unknown"
    return detail if isinstance(detail, str) else "invalid_arguments"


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


async def telegram_send_prepare(ctx: Context, chat_id: Peer, text: Text,
                                reply_to: MessageId | None = None) -> dict[str, Any]:
    """Ask the owner to send a message as him. Use [descriptive words](https://address) for links. The recipient sees clickable words. To anyone else it only prepares a draft and sends nothing by itself: Vera's Telegram bot shows the owner the recipient and text with Send / Cancel buttons, and the server sends only after he presses Send (within 10 minutes). EXCEPTION, chat_id of the owner himself: this call DOES deliver, Vera's bot passes the text on to him at once, without buttons (status "queued"). There is no draft step for it, so call it only with the final text. Returns pending_id; check telegram_send_status."""
    return await _call(ctx, "prepare", chat_id=chat_id, text=text, reply_to=reply_to)


async def telegram_send_status(ctx: Context, pending_id: PendingId) -> dict[str, Any]:
    """Status of a prepared send (pending_id) or a direct send (its send_id): queued (a message to the owner himself, not delivered yet), pending, approved, sending, sent (with message_id), cancelled, expired, failed, rejected, or unknown (check telegram_history before sending again). For a direct send, owner_notice tells whether the owner's notice in Vera's bot is queued, sending or delivered."""
    return await _call(ctx, "status", pending_id=pending_id)


async def telegram_send(ctx: Context, chat_id: Peer, text: DirectText, request_id: RequestId,
                        reply_to: MessageId | None = None,
                        task_id: TaskId | None = None) -> dict[str, Any]:
    """Send a message as the owner right away, without his confirmation. Use [descriptive words](https://address) for links. The recipient sees clickable words. Works only if he granted direct sending; otherwise use telegram_send_prepare. request_id: a new unique id (8-64 of A-Z a-z 0-9 _ . : -) per message; retrying with the same request_id never sends twice and returns the first result. Limited per minute and per day; the owner gets a notice in Vera's bot for every send. A message to the owner himself (his own chat_id) is delivered by Vera's bot instead, status "queued". The reply's send_id can be passed to telegram_send_status. On an unknown result check telegram_history instead of sending with a new id. task_id: the Office card, whose journal gets the recipient and time without the text."""
    return await _call(ctx, "send_direct", chat_id=chat_id, text=text, reply_to=reply_to,
                       request_id=request_id, **({"task_id": task_id} if task_id else {}))


def register_telegram_tools(server: Any) -> None:
    for tool in (telegram_chats, telegram_history, telegram_search, telegram_send_status):
        server.tool(annotations=ToolAnnotations(readOnlyHint=True))(tool)
    server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                            idempotentHint=False))(telegram_send_prepare)
    server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                            idempotentHint=False, openWorldHint=True))(telegram_send)
