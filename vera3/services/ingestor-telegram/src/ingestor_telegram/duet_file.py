"""The original of any file in the owner's Telegram dialogs, for Duet and DOT through the hub.

The owner's decision of 2026-12-25: full access, no confirmation and no notice.
A large file comes in parts, because one answer of the hub is at most 8 MiB. Nothing is stored.
"""
from __future__ import annotations

from base64 import b64encode
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field
from telethon import TelegramClient
from vera_shared.db.duet_usage import Denied

from ingestor_telegram.duet_dialogs import find_dialog
from ingestor_telegram.media_payload import media_mime

REQUEST = 512 * 1024
PART = 8 * REQUEST  # 4 MiB, a third more in base64


class ReadFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat_id: Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
    message_id: Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]
    part: Annotated[int, Field(strict=True, ge=0, le=100_000)] = 0


async def read(client: TelegramClient, args: ReadFile) -> dict[str, Any]:
    dialog = await find_dialog(client, args.chat_id)
    message = await client.get_messages(dialog.input_entity, ids=args.message_id)
    if message is None:
        raise Denied(404, "message_not_found")
    file = getattr(message, "file", None)
    if file is None:
        raise Denied(404, "no_file")
    data = bytearray()
    async for chunk in client.iter_download(file.media, offset=args.part * PART,
                                            limit=PART // REQUEST, request_size=REQUEST):
        data += chunk
    if not data:
        raise Denied(404, "no_such_part" if args.part else "no_file")
    size = file.size or None
    more = args.part * PART + len(data) < size if size else len(data) == PART
    return {"chat_id": args.chat_id, "message_id": args.message_id, "name": file.name,
            "mime": media_mime(message) or "application/octet-stream", "size": size,
            "part": args.part, "next_part": args.part + 1 if more else None,
            "content": b64encode(bytes(data)).decode("ascii")}
