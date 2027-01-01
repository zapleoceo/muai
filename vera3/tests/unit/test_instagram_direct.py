"""Direct becomes events once, with honest authorship and without touching read marks."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from dashboard import background, instagram_worker
from test_instagram import connected, provider  # noqa: F401
from vera_shared.ingest import OWNER, resolve_author
from vera_shared.instagram import direct, service

NOW = datetime(2027, 1, 1, 12, 0)


def message(ident: str, user: str | None, text: str | None = "hi", age: timedelta = timedelta(hours=1), kind="text"):
    at = (NOW - age).replace(tzinfo=UTC).timestamp()
    return SimpleNamespace(id=ident, user_id=user, text=text, item_type=kind, timestamp=datetime.fromtimestamp(at))


def thread(*messages):
    return SimpleNamespace(id="7", thread_title="Reader", is_group=False, messages=list(messages),
                           users=[SimpleNamespace(pk="9", username="reader")])


@pytest.fixture
def written(monkeypatch):
    rows: dict[str, dict] = {}

    async def insert(events):
        fresh = [e for e in events if e["source_event_id"] not in rows]
        rows.update({e["source_event_id"]: e for e in fresh})
        return fresh

    monkeypatch.setattr(direct, "insert_events", insert)
    monkeypatch.setattr(direct, "sync_author_entities", AsyncMock())
    return rows


@pytest.mark.asyncio
async def test_direct_is_stored_once_with_its_author_and_time(provider, written):  # noqa: F811
    await connected()
    provider.direct_threads.return_value = [thread(
        message("3", "9", age=timedelta(minutes=5)), message("2", "42", "mine"), message("1", None, age=timedelta(hours=2)),
        message("0", "9", age=timedelta(days=8)))]
    assert await direct.collect(NOW) == 3
    assert await direct.collect(NOW) == 0
    provider.direct_threads.assert_called_with(amount=20, thread_message_limit=20)
    provider.direct_message_seen.assert_not_called()
    provider.direct_send_seen.assert_not_called()
    assert list(written) == ["ig:7:1", "ig:7:2", "ig:7:3"]
    unknown, mine, theirs = written.values()
    assert theirs["occurred_at"] == NOW - timedelta(minutes=5)
    assert theirs["account"] == "42"
    assert resolve_author("instagram", theirs["metadata_"]) == ("instagram", "user:9")
    assert resolve_author("instagram", mine["metadata_"]) is OWNER
    assert resolve_author("instagram", unknown["metadata_"]) is None
    assert direct.author_of(theirs)["identifier"] == "user:9"
    assert direct.author_of(mine) is None and direct.author_of(unknown) is None


@pytest.mark.asyncio
async def test_attachment_without_text_is_named_by_its_kind(provider, written):  # noqa: F811
    await connected()
    provider.direct_threads.return_value = [thread(message("1", "9", None, kind="voice_media"))]
    await direct.collect(NOW)
    assert written["ig:7:1"]["content_text"].endswith("---\n[Instagram: voice_media]")


@pytest.mark.asyncio
@pytest.mark.parametrize(("target", "link"), [
    ("https://www.instagram.com/reel/abc/?igsh=track&id=1", "\nhttps://www.instagram.com/reel/abc/"),
    ("instagram://media?id=1", ""), ("https://instagram.com.evil.test/reel/abc/", ""), ("http://[broken", "")])
async def test_shared_post_keeps_its_source_apart_from_the_sender(provider, written, target, link):  # noqa: F811
    await connected()
    shared = message("1", "9", "look", kind="xma_clip")
    shared.xma_share = SimpleNamespace(video_url=target, title="Buy\n now " + "x" * 600, header_title_text="shop",
                                       preview_url="https://cdn.test/signed")
    provider.direct_threads.return_value = [thread(shared)]
    await direct.collect(NOW)
    body = written["ig:7:1"]["content_text"].split("---\n", 1)[1]
    caption = ("Buy now " + "x" * 600)[:500]
    assert body == ("look\n[Instagram: xma_clip, пересланная публикация, не слова отправителя]\n"
                    f"Автор публикации: shop\nПодпись публикации: {caption}{link}")


@pytest.mark.asyncio
async def test_shared_post_without_details_is_named_by_its_kind(provider, written):  # noqa: F811
    await connected()
    shared = message("1", "9", None, kind="xma_media_share")
    shared.xma_share = SimpleNamespace(video_url="instagram://media?id=1", title=None, header_title_text=None)
    provider.direct_threads.return_value = [thread(shared)]
    await direct.collect(NOW)
    assert written["ig:7:1"]["content_text"].endswith("---\n[Instagram: xma_media_share]")


@pytest.mark.asyncio
async def test_closed_login_is_not_asked_again(provider, written):  # noqa: F811
    await connected()
    provider.direct_threads.side_effect = type("LoginRequired", (Exception,), {})("private-session")
    for _ in range(2):
        with pytest.raises(direct.DirectError, match="^expired$"):
            await direct.collect(NOW)
    assert provider.direct_threads.call_count == 1
    assert (await service.run("status"))["state"] == "expired"
    assert written == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "rest"), [(None, 600), (direct.DirectError("challenge"), 3600), (OSError(), 3600)])
async def test_refusal_slows_the_loop_down(monkeypatch, error, rest):
    monkeypatch.setattr(direct, "collect", AsyncMock(return_value=1, side_effect=error))
    monkeypatch.setattr(instagram_worker, "pause", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await instagram_worker.loop()
    instagram_worker.pause.assert_awaited_once_with(rest)


@pytest.mark.parametrize(("value", "runs"), [(None, False), ("off", False), ("on", True)])
def test_intake_runs_only_when_switched_on(monkeypatch, value, runs):
    monkeypatch.delenv("INSTAGRAM_DIRECT", raising=False)
    if value:
        monkeypatch.setenv("INSTAGRAM_DIRECT", value)
    assert ("instagram-direct" in {s.name for s in background.specs(asyncio.Event())}) is runs
