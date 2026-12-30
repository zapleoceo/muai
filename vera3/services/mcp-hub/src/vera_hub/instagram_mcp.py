"""Instagram stdio upstream; access remains governed by the hub project grants."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from vera_shared.instagram import service

from vera_hub.stdio_server import StdioTools, serve

PARAMS = {
    "posts": ({"amount": "integer"}, []),
    "comments": ({"media_id": "string", "amount": "integer"}, ["media_id"]),
    "reply_comment": (
        {"media_id": "string", "comment_id": "string", "text": "string"},
        ["media_id", "comment_id", "text"],
    ),
    "dialogs": ({"amount": "integer"}, []),
    "messages": ({"thread_id": "string", "amount": "integer"}, ["thread_id"]),
    "send_message": ({"thread_id": "string", "text": "string"}, ["thread_id", "text"]),
    "publish_photo": (
        {"image_base64": "string", "caption": "string"},
        ["image_base64", "caption"],
    ),
    "status": ({}, []),
}
DESCRIPTIONS = {
    "posts": "Read own posts with like and comment counts; defaults to three.",
    "comments": "Read comments under an Instagram post.",
    "reply_comment": "Reply to an Instagram comment.",
    "dialogs": "List Instagram Direct dialogs.",
    "messages": "Read messages in an Instagram Direct dialog.",
    "send_message": "Send a message to an existing Instagram Direct dialog.",
    "publish_photo": "Publish a JPEG image (base64) and caption to Instagram.",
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
                    "properties": {key: {"type": kind} for key, kind in props.items()},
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
                if props[key] == "integer":
                    if type(value) is not int or value < 1:
                        raise ValueError
                elif not isinstance(value, str) or (not value and key != "caption"):
                    raise ValueError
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


def main() -> None:
    asyncio.run(serve(InstagramConnector()))


if __name__ == "__main__":
    main()
