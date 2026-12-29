"""Private asset operations for an already authenticated Wiki actor."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Literal, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge import attachment_repo as repo
from vera_shared.knowledge.notes import Actor, NotFound, Refused, require_confirmed
from vera_shared.knowledge.notes_repo import open_section

Action = Literal["list", "attach", "preview", "download"]
MAX_BYTES = 8 * 1024 * 1024
PHOTO_SECTION = "Фото и визуальные референсы"


@dataclass(frozen=True)
class Media:
    asset_id: str
    revision: str
    source: str
    kind: Literal["document", "image", "link"]
    name: str
    mime: str
    date: datetime
    size: int | None  # None: the source tells it only with the file itself
    checksum: str | None
    rights: str
    origin: Literal["original", "generated"]


class PrivateMedia(Protocol):
    """Implementations check source, actor and operation live, and return None on denial."""

    async def resolve(self, actor: Actor, reference: str, action: Action) -> Media | None: ...

    async def current(self, actor: Actor, asset_id: str, revision: str) -> bool:
        """True while the actor may see this very revision. Answers from stored data, without reading the file."""
        ...

    async def read(
        self, actor: Actor, asset_id: str, revision: str, action: Literal["preview", "download"],
        max_bytes: int,
    ) -> bytes | None:
        """Read only this authorized revision, bounded at the source. Never follow a caller URL."""
        ...


def available(media: Media | None) -> bool:
    return bool(media and media.revision and media.asset_id.strip() == media.asset_id
                and 0 < len(media.asset_id) <= 256 and media.kind in {"image", "document", "link"}
                and 0 <= (media.size or 0) <= MAX_BYTES and media.origin in {"original", "generated"})


class Attachments:
    def __init__(self, db: AsyncSession, actor: Actor, source: PrivateMedia) -> None:
        self.db, self.actor, self.source = db, actor, source

    async def attach(self, section: int, reference: str, caption: str, purpose: str, confirmed: bool) -> str:
        await open_section(self.db, self.actor, section)
        require_confirmed(confirmed)
        if max(len(caption), len(purpose)) > 1000:
            raise ValueError("annotation too long")
        await self.db.commit()  # the source may be slow: no connection is held while it answers
        media = await self.source.resolve(self.actor, reference, "attach")
        if media is None or not available(media):
            raise NotFound("attachment unavailable")
        await open_section(self.db, self.actor, section)  # it may have been closed while the source answered
        await repo.attach(self.db, section, media.asset_id, caption, purpose, media.revision)
        if await repo.bound_revision(self.db, section, media.asset_id) != media.revision:
            raise NotFound("existing attachment requires renewal")
        return media.asset_id

    async def detach(self, section: int, asset_id: str, confirmed: bool) -> None:
        await open_section(self.db, self.actor, section)
        require_confirmed(confirmed)
        await repo.detach(self.db, section, asset_id)

    async def listing(self, section: int, offset: int, limit: int) -> dict:
        await open_section(self.db, self.actor, section)
        if offset < 0 or not 1 <= limit <= 50:
            raise ValueError("invalid page")
        rows = await repo.references(self.db, section, offset, limit + 1)
        await self.db.commit()
        items = []
        for asset_id, revision, caption, purpose in rows[:limit]:
            media = await self.source.resolve(self.actor, asset_id, "list")
            if media and available(media) and (media.asset_id, media.revision) == (asset_id, revision):
                items.append({**asdict(media), "date": media.date.isoformat(), "caption": caption,
                              "purpose": purpose})
        # The source answers one file at a time: by the end an earlier one may be closed, detached or replaced.
        await open_section(self.db, self.actor, section)
        bound = {(row[0], row[1]) for row in await repo.references(self.db, section, offset, limit + 1)}
        items = [i for i in items if (i["asset_id"], i["revision"]) in bound
                 and await self.source.current(self.actor, i["asset_id"], i["revision"])]
        return {"attachments": items, "closed": len(rows[:limit]) - len(items),
                "next_offset": offset + limit if len(rows) > limit else None}

    async def content(self, section: int, asset_id: str, action: Literal["preview", "download"],
                      ) -> tuple[Media, bytes]:
        await open_section(self.db, self.actor, section)
        if action not in {"preview", "download"}:
            raise Refused("unsupported operation")
        revision = await repo.bound_revision(self.db, section, asset_id)
        if revision is None:
            raise NotFound("attachment unavailable")
        await self.db.commit()
        media = await self.source.resolve(self.actor, asset_id, action)
        if not media or not available(media) or (media.asset_id, media.revision) != (asset_id, revision):
            raise NotFound("attachment unavailable")
        data = await self.source.read(self.actor, asset_id, revision, action, MAX_BYTES)
        if data is None or len(data) > MAX_BYTES:
            raise NotFound("attachment unavailable")
        await open_section(self.db, self.actor, section)
        if await repo.bound_revision(self.db, section, asset_id) != revision:
            raise NotFound("attachment unavailable")
        return media, data
