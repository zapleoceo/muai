"""Gmail read-only MIME lookup for a single stored message. No token or file cache."""
from __future__ import annotations

import re
from collections.abc import Iterator

from sqlalchemy import select
from vera_shared.crypto import decrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.ingest.gmail_ids import message_id

from dashboard import gmail_oauth_service as oauth
from dashboard.console.inbox import media_source as media
from dashboard.console.inbox.policy import Row


async def _headers(account: str) -> dict[str, str]:
    async with get_session() as s:
        refresh = await s.scalar(select(GmailAccountRow.refresh_token_enc).where(
            GmailAccountRow.email == account, GmailAccountRow.is_active.is_(True),
            GmailAccountRow.needs_reauth.is_(False)))
    if not refresh or not oauth.gmail_oauth_configured():
        raise media.Unavailable
    result = await media.request_json("POST", "https://oauth2.googleapis.com/token", data={
        "grant_type": "refresh_token", "refresh_token": decrypt(refresh),
        "client_id": oauth.CLIENT_ID, "client_secret": oauth.CLIENT_SECRET,
    })
    if not result.get("access_token"):
        raise media.Unavailable
    return {"Authorization": "Bearer " + result["access_token"]}


def _parts(node: Row) -> Iterator[Row]:
    mime = node.get("mimeType", "")
    if node.get("filename") or mime.startswith(("image/", "video/", "audio/", "application/")):
        yield node
    else:
        for child in node.get("parts") or []:
            yield from _parts(child)


async def gmail(row: Row, index: int | None) -> tuple[list[media.File], bytes | None]:
    mid = message_id(row["account"] or "", row["source_event_id"])
    if not row["account"] or not re.fullmatch(r"[0-9a-fA-F]{1,32}", mid):
        raise media.Unavailable
    headers = await _headers(row["account"])
    url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{mid}"
    message = await media.request_json("GET", url, headers=headers, params={"format": "full"})
    if message.get("id") != mid:
        raise media.Unavailable
    files, data = [], None
    for pos, part in enumerate(_parts(message["payload"])):
        body = part.get("body") or {}
        item = media.describe({**part, "size": body.get("size")})
        key = body.get("attachmentId") or ""
        if not body.get("data") and not re.fullmatch(r"[\w-]{1,2048}={0,2}", key, re.ASCII):
            item.problem = "Источник не предоставил доступ к файлу"
        elif index == pos and not item.problem:
            if not body.get("data"):
                body = await media.request_json("GET", f"{url}/attachments/{key}", headers=headers)
            data = media.decode(body.get("data"))
        files.append(item)
    return (files, data) if files else media.stored(row, index)
