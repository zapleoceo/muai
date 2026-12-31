"""Built-in Instagram adapter. The registry enforces connector and tool grants."""

from __future__ import annotations

import json
from typing import Any

from vera_shared.instagram import service

from vera_hub.errors import UpstreamError
from vera_hub.message_hints import LOCKED, social
from vera_hub.stdio_server import StdioTools

PARAMS = {
    "posts": ({"amount": "integer"}, []),
    "comments": ({"media_id": "string", "amount": "integer"}, ["media_id"]),
    "reply_comment": (
        {"media_id": "string", "comment_id": "string", "text": "string", "locked": "boolean"},
        ["media_id", "comment_id", "text"],
    ),
    "dialogs": ({"amount": "integer"}, []),
    "messages": ({"thread_id": "string", "amount": "integer"}, ["thread_id"]),
    "send_message": ({"thread_id": "string", "text": "string", "locked": "boolean"}, ["thread_id", "text"]),
    "publish_photo": (
        {"image_base64": "string", "caption": "string", "locked": "boolean"},
        ["image_base64", "caption"],
    ),
    "status": ({}, []),
}
DESCRIPTIONS = {
    "posts": "Read own posts with like and comment counts; defaults to three.",
    "comments": "Read comments under an Instagram post.",
    "reply_comment": "Reply to an Instagram comment. " + social("instagram", "public", "reply"),
    "dialogs": "List Instagram Direct dialogs.",
    "messages": "Read messages in an Instagram Direct dialog.",
    "send_message": "Send to an existing Instagram Direct dialog. " + social("instagram", "external", "reply"),
    "publish_photo": "Publish a JPEG (base64) and caption. " + social("instagram", "public", "post"),
    "status": "Read Instagram session status without credentials.",
}


class InstagramConnector(StdioTools):
    server_info = {"name": "vera-instagram", "version": "1.0.0"}

    def tool_specs(self) -> list[dict[str, Any]]:
        return [
            {
                "name": name,
                "description": DESCRIPTIONS[name],
                "inputSchema": {
                    "type": "object",
                    "properties": {key: LOCKED if key == "locked" else {"type": kind}
                                   for key, kind in props.items()},
                    "required": required,
                    "additionalProperties": False,
                },
                "annotations": {
                    "readOnlyHint": name
                    not in {"reply_comment", "send_message", "publish_photo"},
                    "idempotentHint": False,
                },
            }
            for name, (props, required) in PARAMS.items()
        ]

    async def call_tool(
        self, name: str, args: dict[str, Any], params: dict[str, Any]
    ) -> dict[str, Any]:
        del params  # StdioTools supplies the request envelope. Only validated tool arguments reach the provider.
        try:
            if name not in PARAMS:
                raise ValueError
            props, required = PARAMS[name]
            if args.keys() - props.keys() or any(key not in args for key in required):
                raise ValueError
            for key, value in args.items():
                if props[key] == "boolean":
                    if type(value) is not bool:
                        raise ValueError
                elif props[key] == "integer":
                    if type(value) is not int or value < 1:
                        raise ValueError
                elif not isinstance(value, str) or (not value and key != "caption"):
                    raise ValueError
            if "locked" in args:
                payload = args.copy()
                locked = payload.pop("locked")
                data = await service.run(name, payload, locked=locked)
            else:
                data = await service.run(name, args)
        except ValueError:
            data = {"error": "Invalid Instagram arguments"}
        except Exception:
            data = {
                "error": "Instagram connector unavailable; check the console status"
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(data, ensure_ascii=False, default=str),
                }
            ],
            "isError": "error" in data,
            "structuredContent": data,
        }


    async def request(
        self, method: str, params: dict[str, Any], extra: dict[str, str] | None = None
    ) -> dict[str, Any]:
        del extra
        if method == "tools/list":
            try:
                linked = (await service.run("status")).get("linked") is True
            except Exception:
                raise UpstreamError("down", "Instagram status unavailable") from None
            if not linked:
                raise UpstreamError("down", "Reconnect Instagram in the console")
        reply = await self.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if reply is None or "error" in reply:
            raise UpstreamError("protocol", "Invalid Instagram MCP request")
        return reply["result"]

    async def close(self) -> None:
        pass
