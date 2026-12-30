"""Persistent single-NAS pull queue."""
from __future__ import annotations

from typing import Any

from sqlalchemy import text
from vera_shared.db.engine import get_session


async def row(sql: str, **params: object) -> dict[str, Any] | None:
    async with get_session() as session:
        result = await session.execute(text(sql), params)
        value = result.mappings().first()
        await session.commit()
        return dict(value) if value else None


async def enqueue(url: str) -> dict[str, Any] | None:
    return await row("""
        INSERT INTO nas_delivery(torrent_url) VALUES (:url)
        ON CONFLICT (torrent_url) DO UPDATE SET torrent_url = EXCLUDED.torrent_url
        RETURNING id, status, error
    """, url=url)


async def pending() -> dict[str, Any] | None:
    return await row("""
        SELECT id, torrent_url FROM nas_delivery
        WHERE status = 'queued' ORDER BY id LIMIT 1
    """)


async def status(job_id: int) -> dict[str, Any] | None:
    return await row("SELECT id, status, error FROM nas_delivery WHERE id=:id", id=job_id)


async def finish(job_id: int, error: str | None) -> dict[str, Any] | None:
    return await row("""
        UPDATE nas_delivery SET status=:status, error=:error
        WHERE id=:id AND (status='queued' OR (status=:status AND error IS NOT DISTINCT FROM :error))
        RETURNING id, status, error
    """, id=job_id, status="error" if error else "delivered", error=error)
