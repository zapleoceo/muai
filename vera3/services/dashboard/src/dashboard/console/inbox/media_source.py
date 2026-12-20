"""Bounded, transient reads from trusted services. No caller-supplied URLs."""
from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import re
from dataclasses import dataclass

import httpx
from vera_shared.redact_view import redact_view
from vera_shared.telegram_accounts import SLOT, telegram_account
from vera_shared.telegram_peer import marked_chat_id

from dashboard.console.inbox.policy import Row

MAX_BYTES = 25 * 1024 * 1024
IMAGES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
READ_SLOTS = asyncio.Semaphore(2)
_URL = re.compile(r"""(?i)https?://[^\s<>"']+""")


class Unavailable(Exception):
    """Source details, credentials and failure bodies never leave this boundary."""


def display(text: str) -> str:
    def link(match: re.Match) -> str:
        url = match[0]
        if any(c in url for c in "?#@") or "api.telegram.org/" in url.lower():
            return "[скрытая ссылка]"
        return url

    return redact_view(_URL.sub(link, text))


def filename(value: object, mime: str, fallback: str = "Файл") -> str:
    if isinstance(value, str) and not _URL.search(value):
        name = re.sub(r"[^\w .()+-]", "_", redact_view(value)).strip(" ._")
        if name:
            return name[:180]
    suffix = mimetypes.guess_extension(mime, strict=False) or ""
    return fallback + suffix


@dataclass
class File:
    name: str
    mime: str
    size: int | None = None
    problem: str = ""

    def public(self) -> dict:
        return {"name": self.name, "image": self.mime in IMAGES,
                "size": self.size, "problem": self.problem}


def describe(meta: Row, default: str = "Файл") -> File:
    mime = meta.get("mime") or meta.get("mimeType") or meta.get("mime_type")
    mime = mime.lower() if isinstance(mime, str) else ""
    name = filename(meta.get("name") or meta.get("filename") or meta.get("file_name"), mime, default)
    size = meta.get("size")
    size = size if type(size) is int and size >= 0 else None
    return File(name, mime, size, "Файл больше 25 МБ" if size and size > MAX_BYTES else "")


async def request_json(method: str, url: str, **options) -> Row:
    # Use the transport directly: no automatic redirects, cookie jar or INFO request URLs.
    request = httpx.Request(method, url, **options)
    async with asyncio.timeout(58), httpx.AsyncHTTPTransport() as transport:
        response = await transport.handle_async_request(request)
        try:
            if response.status_code != 200:
                raise Unavailable
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 36 * 1024 * 1024:
                    raise Unavailable
                body.extend(chunk)
            data = json.loads(body)
            if not isinstance(data, dict) or "error" in data:
                raise Unavailable
            return data
        finally:
            await response.aclose()


def decode(value: object) -> bytes:
    if not isinstance(value, str) or not value or len(value) > 4 * ((MAX_BYTES + 2) // 3):
        raise Unavailable
    data = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if not data or len(data) > MAX_BYTES:
        raise Unavailable
    return data


def _peer(row: Row) -> dict:
    meta = row["meta"]
    chat, msg = marked_chat_id(meta), meta.get("msg_id")
    slot = meta.get("telegram_slot", "primary")
    if not isinstance(slot, str) or not re.fullmatch(SLOT, slot):
        raise Unavailable
    prefix = "tg" if slot == "primary" else telegram_account(slot)
    if (not chat or type(msg) is not int or msg <= 0 or row["account"] != telegram_account(slot)
            or row["source_event_id"] not in (f"{prefix}:{chat}:{msg}", f"{prefix}:{meta.get('chat_id')}:{msg}")):
        raise Unavailable
    return {"chat_id": chat, "msg_id": msg, **({"telegram_slot": slot} if slot != "primary" else {})}


async def telegram(row: Row, index: int | None) -> tuple[list[File], bytes | None]:
    meta = row["meta"] or {}
    kind = meta.get("media_kind")
    labels = {"photo": "Фото", "document": "Документ", "video": "Видео", "video_note": "Видеосообщение",
              "voice": "Голосовое сообщение", "audio": "Аудио", "sticker": "Стикер"}
    if kind not in labels:
        return stored(row, index)
    media = meta.get("media_meta") or {}
    if kind == "photo":
        media = {**media, "mime": "image/jpeg"}
    item = describe(media, labels[kind])
    key = os.getenv("INTERNAL_SECRET")
    try:
        peer = _peer(row)
        if not key:
            raise Unavailable
    except Unavailable:
        item.problem = "Нет доступа к оригиналу"
    if item.problem or index not in (None, 0):
        return [item], None
    if index is None and (kind not in ("document", "audio") or media.get("name")):
        return [item], None
    path = "info" if index is None else "download"
    base = os.getenv("TELEGRAM_TOOLS_URL", "http://ingestor-telegram:8000").rstrip("/")
    info = await request_json("POST", f"{base}/media/{path}", json=peer,
                              headers={"X-Internal-Secret": key})
    item = describe({**media, **info}, labels[kind])
    return [item], decode(info.get("b64")) if index == 0 else None


def stored(row: Row, index: int | None) -> tuple[list[File], bytes | None]:
    """Private connectors may already supply bytes or only names. Never follow a URL."""
    extra = row["extra"] if isinstance(row.get("extra"), dict) else {}
    meta = row["meta"] if isinstance(row.get("meta"), dict) else {}
    entries = extra.get("attachments") or meta.get("attachments") or meta.get("files") or []
    if not isinstance(entries, list):
        entries = []
    if not entries and meta.get("media_kind"):
        entries = [meta.get("media_meta") or {}]
    files, data = [], None
    for pos, entry in enumerate(entries):
        fields = entry if isinstance(entry, dict) else {"name": entry}
        item = describe(fields)
        if not fields.get("b64"):
            item.problem = "Источник не предоставил доступ к файлу"
        elif index == pos and not item.problem:
            data = decode(fields["b64"])
        files.append(item)
    return files, data
