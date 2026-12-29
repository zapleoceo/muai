"""A synthetic private source with independent, revocable operation rights."""
from __future__ import annotations

from datetime import UTC, datetime

from vera_shared.knowledge.attachments import Media


class SyntheticMedia:
    def __init__(self) -> None:
        self.meta = Media("mock:1", "v1", "mock-source", "image", "photo.jpg", "image/jpeg", datetime(2026, 1, 1, tzinfo=UTC),
                          8, None, "owner only", "original")
        self.allowed = {"attach", "list", "preview", "download"}
        self.original = b"original"

    async def resolve(self, actor, reference, action):
        if actor.name == "dot" and reference in {"mock-alias", "mock:1"} and action in self.allowed:
            return self.meta
        return None

    async def current(self, actor, asset_id, revision):
        meta = await self.resolve(actor, asset_id, "list")
        return bool(meta and meta.revision == revision)

    async def read(self, actor, asset_id, revision, action, max_bytes):
        meta = await self.resolve(actor, asset_id, action)
        if meta and meta.revision == revision and meta.size <= max_bytes:
            return b"thumbnail" if action == "preview" else self.original
        return None
