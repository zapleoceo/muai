"""Stored events as the private media source of Wiki: the file stays with its event and is read on demand.

The canonical asset ID is `event:<id>:<file index>` or `event:<id>:link:<link index>`. Every call re-reads the
event under the same source rules as Wiki facts and notes, so a closed source closes its attachments.
"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Literal
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.inbox import media_source
from vera_shared.inbox.read_policy import Row
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.attachments import Action, Media
from vera_shared.knowledge.notes import Actor
from vera_shared.knowledge.origins import readable_rows
from vera_shared.knowledge.queue import digest

ReadFiles = Callable[[Row, int | None], Awaitable[tuple[list[media_source.File], bytes | None]]]
_REFERENCE = re.compile(r"event:([1-9][0-9]{0,17})(?::(link:)?([0-9]{1,3}))?")
_LINK = re.compile(r"""https?://[^\s<>"']+""", re.IGNORECASE)
_FAILED = (media_source.Unavailable, httpx.HTTPError, TimeoutError, LookupError, TypeError, ValueError, AttributeError)


async def event_files(row: Row, index: int | None) -> tuple[list[media_source.File], bytes | None]:
    """Files this service can read by itself: Telegram originals and bytes stored with the event."""
    if row["source"] != "telegram":
        return media_source.stored(row, index)
    async with asyncio.timeout(12 if index is None else 60), media_source.READ_SLOTS:
        return await media_source.telegram(row, index)


async def _event(actor: Actor, event_id: int) -> Row | None:
    e = EventRow
    async with get_session() as s:
        if event_id not in await readable_rows(s, [event_id], actor.reader, await load_accounts(s)):
            return None
        row = (await s.execute(select(
            e.source, e.account, e.source_event_id, e.occurred_at, e.content_text, e.content_extra.label("extra"),
            e.metadata_.label("meta")).where(e.id == event_id))).mappings().first()
    return {**row, "meta": row["meta"] or {}} if row else None


class EventMedia:
    """`files` reads an event's files; the dashboard passes its inbox reader, which also opens Gmail."""

    def __init__(self, files: ReadFiles = event_files) -> None:
        self._files = files

    async def resolve(self, actor: Actor, reference: str, action: Action) -> Media | None:
        found = await self._find(actor, reference, with_bytes=False)
        return found[0] if found else None

    async def read(self, actor: Actor, asset_id: str, revision: str, action: Literal["preview", "download"],
                   max_bytes: int) -> bytes | None:
        found = await self._find(actor, asset_id, with_bytes=True)
        if found is None or found[0].revision != revision or not found[1] or len(found[1]) > max_bytes:
            return None
        return found[1]

    async def current(self, actor: Actor, asset_id: str, revision: str) -> bool:
        match = _REFERENCE.fullmatch(asset_id)
        row = await _event(actor, int(match[1])) if match else None
        if match is None or row is None:
            return False
        index = int(match[3] or 0)
        try:
            return (digest(_link(row, index)) if match[2] else _revision(row, index)) == revision
        except IndexError:
            return False

    async def _find(self, actor: Actor, reference: str, *, with_bytes: bool) -> tuple[Media, bytes | None] | None:
        match = _REFERENCE.fullmatch(reference)
        row = await _event(actor, int(match[1])) if match else None
        if match is None or row is None:
            return None
        index = int(match[3] or 0)
        try:
            if match[2]:
                url = _link(row, index)
                item, data = media_source.File(urlsplit(url).hostname or "", "text/uri-list"), url.encode()
                asset, kind, revision = f"event:{match[1]}:link:{index}", "link", digest(url)
            else:
                files, data = await self._files(row, index if with_bytes else None)
                item = files[index]
                kind = "image" if item.mime.startswith("image/") else "document"
                asset, revision = f"event:{match[1]}:{index}", _revision(row, index)
                # The source may have been closed, or its file replaced, while it was being read.
                if not await self.current(actor, asset, revision):
                    return None
        except _FAILED:
            return None
        if item.problem:
            return None
        return Media(asset, revision, row["source"], kind, item.name, item.mime, row["occurred_at"], item.size, None,
                     "owner and personal agents", "original"), data


def _link(row: Row, index: int) -> str:
    return _LINK.findall(row["content_text"] or "")[index].rstrip(".,;:!?)]»")


def _revision(row: Row, index: int) -> str:
    """Changes when the event points to another file, not when its text is recognized or triaged later."""
    meta, extra = row["meta"], row["extra"] or {}
    entries = extra.get("attachments") or meta.get("attachments") or meta.get("files") or []
    entry = entries[index] if isinstance(entries, list) and index < len(entries) else None
    return digest(row["source"], row["account"], row["source_event_id"], meta.get("media_kind"),
                  repr(meta.get("media_meta")), repr(entry))
