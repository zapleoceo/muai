"""The original of any file in the owner's Telegram dialogs, for Duet and DOT through the hub.

The owner's decision of 2026-12-25: full access, no confirmation and no notice.
A large file comes in parts, because one answer of the hub is at most 8 MiB. Nothing is stored.
"""
from __future__ import annotations

from base64 import b64encode
from typing import Annotated, Any
from weakref import WeakKeyDictionary

from pydantic import BaseModel, ConfigDict, Field
from telethon import TelegramClient
from vera_shared.db.duet_usage import Denied

from ingestor_telegram.duet_dialogs import find_dialog
from ingestor_telegram.duet_pages import current_dialogs
from ingestor_telegram.media_payload import media_mime

REQUEST = 512 * 1024
PART = 8 * REQUEST  # 4 MiB, a third more in base64
# Listing all dialogs for each file made Telegram answer with a flood wait. Only the address of a chat is
# kept, per connection: whether it is still a dialog of the owner is asked every time.
_peers: WeakKeyDictionary[TelegramClient, dict[int, Any]] = WeakKeyDictionary()


class ReadFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat_id: Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
    message_id: Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]
    part: Annotated[int, Field(strict=True, ge=0, le=100_000)] = 0


async def _peer(client: TelegramClient, chat_id: int) -> Any:
    known = _peers.setdefault(client, {})
    peer = known.get(chat_id)
    if peer is None:
        peer = known[chat_id] = (await find_dialog(client, chat_id)).input_entity
    elif chat_id not in await current_dialogs(client, [peer]):
        known.pop(chat_id, None)
        raise Denied(404, "dialog_not_found")
    return peer


async def read(client: TelegramClient, args: ReadFile) -> dict[str, Any]:
    message = await client.get_messages(await _peer(client, args.chat_id), ids=args.message_id)
    if message is None:
        raise Denied(404, "message_not_found")
    file = getattr(message, "file", None)
    if file is None:
        raise Denied(404, "no_file")
    data, size, more = await _part(client, message, file, args.part)
    if not data:
        raise Denied(404, "no_such_part" if args.part else "no_file")
    return {"chat_id": args.chat_id, "message_id": args.message_id, "name": file.name,
            "mime": media_mime(message) or "application/octet-stream", "size": size,
            "part": args.part, "next_part": args.part + 1 if more else None,
            "content": b64encode(data).decode("ascii")}


async def _part(client: TelegramClient, message: Any, file: Any,
                part: int) -> tuple[bytes, int | None, bool]:
    start = part * PART
    if message.photo:
        # iter_download takes the last size in the list, download_media the largest one.
        photo = await client.download_media(file.media, file=bytes) or b""
        return photo[start:start + PART], len(photo), start + PART < len(photo)
    size = file.size or None
    data = bytearray()
    # With no size known, one more request shows whether there is a next part.
    async for chunk in client.iter_download(file.media, offset=start, request_size=REQUEST,
                                            limit=PART // REQUEST + (size is None)):
        data += chunk
    more = start + PART < size if size else len(data) > PART
    return bytes(data[:PART]), size, more
