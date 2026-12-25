"""One original file the owner himself sent in Telegram, for Duet and DOT through the hub.

The owner allowed it on 2026-12-25: only a file he sent, on his direct request, one per call.
Nothing is stored and no link is made: the bytes go straight into the answer.
"""
from __future__ import annotations

from base64 import b64encode
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field
from telethon import TelegramClient
from vera_shared.db.duet_usage import Denied

from ingestor_telegram.duet_dialogs import find_dialog
from ingestor_telegram.media_download import (
    MediaDownloadTimeout,
    MediaTooLarge,
    download_capped,
)
from ingestor_telegram.media_payload import media_mime

# The hub takes answers up to 8 MiB and base64 adds a third.
MAX_BYTES = 5 * 1024 * 1024
TIMEOUT_S = 20.0  # under the 25 s of duet_http.serve
_OFFICE = "application/vnd.openxmlformats-officedocument."
MIMES = frozenset({
    "image/jpeg", "image/png", "image/webp", "image/gif", "application/pdf", "application/json",
    "text/plain", "text/csv", "text/markdown", "application/msword", "application/vnd.ms-excel",
    _OFFICE + "wordprocessingml.document", _OFFICE + "spreadsheetml.sheet",
    _OFFICE + "presentationml.presentation"})


class ReadFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chat_id: Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
    message_id: Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]


async def read(client: TelegramClient, args: ReadFile) -> dict[str, Any]:
    dialog = await find_dialog(client, args.chat_id)
    message = await client.get_messages(dialog.input_entity, ids=args.message_id)
    if message is None:
        raise Denied(404, "message_not_found")
    if not message.out:
        raise Denied(403, "not_sent_by_owner")
    file = getattr(message, "file", None)
    if file is None:
        raise Denied(404, "no_file")
    mime = media_mime(message)
    if mime not in MIMES:
        raise Denied(415, "file_type_not_allowed")
    if not file.size:  # an unknown size could not be refused before the download
        raise Denied(413, "file_size_unknown")
    try:
        data = await download_capped(message, max_bytes=MAX_BYTES, timeout_s=TIMEOUT_S)
    except MediaTooLarge:
        raise Denied(413, "file_too_large") from None
    except MediaDownloadTimeout:
        raise Denied(504, "download_timeout") from None
    if not data:
        raise Denied(404, "no_file")
    return {"chat_id": args.chat_id, "message_id": args.message_id, "name": file.name,
            "mime": mime, "size": len(data), "content": b64encode(data).decode("ascii")}
