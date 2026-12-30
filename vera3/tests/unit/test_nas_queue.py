from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from gateway import nas_queue

URL = "https://releases.ubuntu.com/24.04/ubuntu-24.04.5-live-server-amd64.iso.torrent"


@pytest.mark.asyncio
async def test_producer_scope_and_official_catalog(monkeypatch):
    save = AsyncMock(return_value={"id": 7, "status": "queued", "error": None})
    monkeypatch.setattr(nas_queue.repo, "enqueue", save)
    monkeypatch.setenv("NAS_QUEUE_PRODUCER_TOKEN", "producer")
    for value, key, status in (
        (URL, "worker", 401), (URL + "?other", "producer", 422),
        (URL.replace("24.04/", "22.04/"), "producer", 422),
        ("magnet:?xt=invalid", "producer", 422),
    ):
        with pytest.raises(HTTPException) as error:
            await nas_queue.submit(nas_queue.Reference(torrent_url=value), "Bearer " + key)
        assert error.value.status_code == status
    save.assert_not_awaited()
    result = await nas_queue.submit(nas_queue.Reference(torrent_url=URL), "Bearer producer")
    assert result["id"] == 7


@pytest.mark.asyncio
async def test_unconfigured_consumer_is_disabled(monkeypatch):
    monkeypatch.delenv("NAS_QUEUE_WORKER_TOKEN", raising=False)
    with pytest.raises(HTTPException) as error:
        await nas_queue.pull("Bearer producer")
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_magnet_requires_exact_official_hash(monkeypatch):
    known = "a" * 40
    url = "magnet:?xt=urn:btih:" + known
    monkeypatch.setenv("NAS_QUEUE_PRODUCER_TOKEN", "producer")
    monkeypatch.setenv("NAS_QUEUE_OFFICIAL_BTIH", known)
    save = AsyncMock(return_value={"id": 8})
    monkeypatch.setattr(nas_queue.repo, "enqueue", save)
    assert await nas_queue.submit(nas_queue.Reference(torrent_url=url), "Bearer producer") == {"id": 8}
    with pytest.raises(HTTPException):
        await nas_queue.submit(nas_queue.Reference(torrent_url=url + "&tr=x"), "Bearer producer")
    save.assert_awaited_once_with(url)


@pytest.mark.asyncio
async def test_storage_repeat_and_conflicting_receipt(monkeypatch):
    from contextlib import asynccontextmanager

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(engine)
    async with engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE nas_delivery (
              id INTEGER PRIMARY KEY, torrent_url TEXT UNIQUE,
              status TEXT DEFAULT 'queued', error TEXT
            )
        """))

    @asynccontextmanager
    async def session():
        async with sessions() as db:
            yield db

    repo = nas_queue.repo
    monkeypatch.setattr(repo, "get_session", session)
    try:
        job = await repo.enqueue(URL)
        assert await repo.enqueue(URL) == job
        assert await repo.pending() == {"id": job["id"], "torrent_url": URL}
        done = await repo.finish(job["id"], None)
        assert done["status"] == "delivered"
        assert await repo.finish(job["id"], None) == done
        assert await repo.finish(job["id"], "publication_uncertain") is None
        assert await repo.enqueue(URL) == done
        assert await repo.pending() is None
    finally:
        await engine.dispose()
