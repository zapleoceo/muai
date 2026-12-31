"""Threads adapter inside the hub: credentials never enter a child process."""
from __future__ import annotations

import json
import time
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from vera_shared.hub.secrets import HubKeyMissing
from vera_shared.threads import repo, service
from vera_shared.threads.api import ThreadsAPI, ThreadsError

from vera_hub.errors import UpstreamError
from vera_hub.message_hints import LOCKED, social
from vera_hub.stdio_server import StdioTools

READ = {"profile", "posts", "replies", "mentions", "insights", "search"}
PROPERTIES: dict[str, dict[str, Any]] = {
    "profile": {},
    "posts": {"limit": {"type": "integer"}, "after": {"type": "string"}},
    "replies": {"post_id": {"type": "string"}, "after": {"type": "string"}},
    "mentions": {"after": {"type": "string"}},
    "insights": {"post_id": {"type": "string"}},
    "search": {"query": {"type": "string"}, "after": {"type": "string"}},
    "publish": {"text": {"type": "string"}, "images": {"type": "array", "items": {"type": "string"}},
                "reply_to_id": {"type": "string"}, "locked": LOCKED},
    "manage_reply": {"post_id": {"type": "string"}, "hide": {"type": "boolean"}},
    "delete": {"post_id": {"type": "string"}},
    "publish_container": {"container_id": {"type": "string"}},
}
DESCRIPTIONS = {
    "profile": "Read the connected Threads profile.",
    "posts": "Read own Threads posts, newest first; paginate with after.",
    "replies": "Read replies to a post.",
    "mentions": "Read posts mentioning the connected account.",
    "insights": "Read post statistics.",
    "search": "Search Threads by keyword.",
    "publish": ("Publish text, an image or a carousel. Set reply_to_id to reply. No confirmation needed. "
                + social("threads", "public", "post")
                + " Для ответа с reply_to_id выбери purpose=reply и сразу ответь на вопрос."),
    "manage_reply": "Hide or unhide a reply to your post.",
    "delete": "Delete your own Threads post.",
    "publish_container": "Finish publishing a processing media container returned by publish. Reuse its ID.",
}


class ThreadsConnector(StdioTools):
    server_info = {"name": "vera-threads", "version": "1.0"}

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.api = ThreadsAPI(http)

    def tool_specs(self) -> list[dict[str, Any]]:
        return [{"name": name, "description": DESCRIPTIONS[name],
                 "inputSchema": {"type": "object", "properties": props, "additionalProperties": False,
                                 "required": [key for key in ("post_id", "hide", "query", "container_id")
                                              if key in props]},
                 "annotations": {"readOnlyHint": name in READ,
                                 "destructiveHint": name == "delete", "openWorldHint": True}}
                for name, props in PROPERTIES.items()]

    async def call_tool(self, name: str, args: dict[str, Any],
                        params: dict[str, Any]) -> dict[str, Any]:
        try:
            if name not in PROPERTIES or args.keys() - PROPERTIES[name].keys():
                raise ThreadsError("Unknown tool or argument")
            types = {"string": str, "integer": int, "boolean": bool, "array": list}
            if any(type(value) is not types[PROPERTIES[name][key]["type"]] for key, value in args.items()):
                raise ThreadsError("Invalid argument type")
            payload = args.copy()
            locked = payload.pop("locked", False)
            body = await service.call(name, payload, self.api, locked=locked)
        except (ThreadsError, HubKeyMissing, InvalidToken) as exc:
            message = str(exc) if isinstance(exc, ThreadsError) else "Threads credentials unavailable"
            return {"content": [{"type": "text", "text": message}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(body, ensure_ascii=False)}],
                "structuredContent": body, "isError": False}

    async def request(self, method: str, params: dict[str, Any],
                      extra: dict[str, str] | None = None) -> dict[str, Any]:
        if method == "tools/list":
            _, grant = await repo.snapshot(repo.GRANT)
            if not grant or grant["expires_at"] <= time.time():
                raise UpstreamError("down", "Reconnect Threads in the console")
        reply = await self.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if reply is None or "error" in reply:
            raise ThreadsError("Unknown Threads MCP method")
        return reply["result"]

    async def close(self) -> None:
        pass
