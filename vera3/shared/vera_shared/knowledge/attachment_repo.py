"""Section-to-asset references. Callers must authorize both resources before access."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def attach(
    db: AsyncSession, section_id: int, asset_id: str, caption: str, purpose: str
) -> None:
    await db.execute(
        text("""
            INSERT INTO wiki_attachments (section_id, asset_id, caption, purpose)
            VALUES (:section_id, :asset_id, :caption, :purpose)
            ON CONFLICT (section_id, asset_id) DO NOTHING
        """),
        {"section_id": section_id, "asset_id": asset_id, "caption": caption, "purpose": purpose},
    )


async def detach(db: AsyncSession, section_id: int, asset_id: str) -> None:
    await db.execute(
        text("DELETE FROM wiki_attachments WHERE section_id=:section_id AND asset_id=:asset_id"),
        {"section_id": section_id, "asset_id": asset_id},
    )
