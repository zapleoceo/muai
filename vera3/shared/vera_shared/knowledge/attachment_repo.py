"""Section-to-asset references. Callers must authorize both resources before access."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def attach(
    db: AsyncSession, section_id: int, asset_id: str, caption: str, purpose: str, revision: str | None = None
) -> None:
    await db.execute(
        text("""
            INSERT INTO wiki_attachments (section_id, asset_id, caption, purpose, revision)
            VALUES (:section_id, :asset_id, :caption, :purpose, :revision)
            ON CONFLICT (section_id, asset_id) DO NOTHING
        """),
        {"section_id": section_id, "asset_id": asset_id, "caption": caption, "purpose": purpose,
         "revision": revision},
    )


async def detach(db: AsyncSession, section_id: int, asset_id: str) -> None:
    await db.execute(
        text("DELETE FROM wiki_attachments WHERE section_id=:section_id AND asset_id=:asset_id"),
        {"section_id": section_id, "asset_id": asset_id},
    )


async def references(db: AsyncSession, section_id: int, offset: int, limit: int) -> list:
    result = await db.execute(text("""
        SELECT asset_id, revision, caption, purpose FROM wiki_attachments
        WHERE section_id=:section ORDER BY asset_id LIMIT :limit OFFSET :offset
    """), {"section": section_id, "limit": limit, "offset": offset})
    return list(result.all())


async def bound_revision(db: AsyncSession, section_id: int, asset_id: str) -> str | None:
    result = await db.execute(text("""
        SELECT revision FROM wiki_attachments WHERE section_id=:section AND asset_id=:asset
    """), {"section": section_id, "asset": asset_id})
    return result.scalar_one_or_none()
