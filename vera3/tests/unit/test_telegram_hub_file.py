"""The hub gives Duet and DOT the original of any file in the owner's dialogs, large ones in parts."""
from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest
from ingestor_telegram import duet_file
from sqlalchemy import select
from telegram_duet_support import SECRET as INTERNAL
from telethon import errors, types
from test_telegram_duet_userbot import CHAT
from test_telegram_hub import add_agent, apps, call
from vera_mcp import telegram_hub_tools
from vera_shared.db import duet_usage
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow

pytestmark = pytest.mark.asyncio
PDF = b"%PDF-1.7 made up"
OWN = {"chat_id": CHAT, "message_id": 5}


def message(data=PDF, mime="application/pdf", *, out=True, photo=False):
    return SimpleNamespace(out=out, file=SimpleNamespace(name="made-up", size=len(data), media=data),
                           photo=photo, document=None if photo else SimpleNamespace(mime_type=mime))


def holds(a, found):
    async def get_messages(peer, *, ids):
        assert (peer, ids) == (CHAT, 5)
        return found

    async def iter_download(media, *, offset, limit, request_size):
        for start in range(offset, min(len(media), offset + limit * request_size), request_size):
            yield media[start:start + request_size]

    async def download_media(media, *, file):
        assert file is bytes
        return media

    a.telegram.get_messages, a.telegram.iter_download = get_messages, iter_download
    a.telegram.download_media = download_media


async def result(a, agent="dot", **args):
    return (await call(a, "telegram_file", agent=agent, **{**OWN, **args})).json()["result"]


@pytest.mark.parametrize("out", [True, False])
async def test_the_original_comes_back_as_a_native_block(monkeypatch, sqlite_db, out):
    async with apps(monkeypatch) as a:
        for agent in ("dot", "claude-duet"):
            await add_agent(agent)
        holds(a, message(out=out))
        for agent in ("dot", "claude-duet"):
            got = await result(a, agent)
            assert got["structuredContent"] == {**OWN, "name": "made-up", "mime": "application/pdf",
                                                "size": len(PDF), "part": 0, "next_part": None}
            assert base64.b64decode(got["content"][1]["resource"]["blob"]) == PDF
        holds(a, message(b"\xff\xd8\xff", photo=True, out=out))
        picture = (await result(a))["content"][1]
        assert (picture["type"], picture["mimeType"]) == ("image", "image/jpeg")
        holds(a, message("Привет".encode(), "text/plain", out=out))
        assert (await result(a))["content"][1]["text"] == "Привет"
        async with get_session() as db:
            rows = list(await db.scalars(select(McpAuditRow).where(McpAuditRow.tool == "file")))
        assert [(r.target_id, r.after, r.status) for r in rows] == [(CHAT, {"message_id": 5}, "done")] * 4


async def test_a_text_that_is_not_utf8_keeps_its_bytes(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        for data in ("Выписка;100".encode("cp1251"), b"a" * (telegram_hub_tools.TEXT_BYTES + 1)):
            holds(a, message(data, "text/csv"))
            got = (await result(a))["content"][1]["resource"]
            assert base64.b64decode(got["blob"]) == data


@pytest.mark.parametrize("length", [16, 20])
@pytest.mark.parametrize("known", [True, False])
async def test_a_large_file_comes_whole_in_parts(monkeypatch, sqlite_db, length, known):
    monkeypatch.setattr(duet_file, "REQUEST", 4)
    monkeypatch.setattr(duet_file, "PART", 8)
    monkeypatch.setattr(duet_usage, "READ_PER_MINUTE", 1)
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        data = bytes(range(length))
        found = message(data, "video/mp4")
        found.file.size = len(data) if known else None
        holds(a, found)
        listings, listed = [], a.telegram.iter_dialogs
        a.telegram.iter_dialogs = lambda: listings.append(1) or listed()
        joined, part = b"", 0
        while part is not None:
            got = await result(a, part=part)
            joined += base64.b64decode(got["content"][1]["resource"]["blob"])
            part = got["structuredContent"]["next_part"]
        assert joined == data
        assert len(listings) == 1
        assert "no_such_part" in (await result(a, part=3))["content"][0]["text"]


async def test_a_group_the_owner_was_removed_from_opens_every_time(monkeypatch, sqlite_db):
    async def forbidden(self, request):
        return SimpleNamespace(chats=[types.ChatForbidden(-CHAT, "Private title")],
                               dialogs=[SimpleNamespace(peer=types.PeerChat(-CHAT), top_message=1)])

    async with apps(monkeypatch) as a:
        await add_agent("dot")
        holds(a, message())
        monkeypatch.setattr(type(a.telegram), "__call__", forbidden)
        for _ in range(3):
            assert "structuredContent" in await result(a)


@pytest.mark.parametrize("closed", [True, False])
async def test_a_chat_the_owner_left_gives_no_files_at_once(monkeypatch, sqlite_db, closed):
    async def without_it(self, request):
        if closed:
            raise errors.ChannelPrivateError(request)
        return SimpleNamespace(chats=[], dialogs=[])

    async def nothing():
        for dialog in ():
            yield dialog

    async with apps(monkeypatch) as a:
        await add_agent("dot")
        holds(a, message())
        assert "structuredContent" in await result(a)
        assert "structuredContent" in await result(a)
        monkeypatch.setattr(type(a.telegram), "__call__", without_it)
        a.telegram.iter_dialogs = nothing
        for args in ({"message_id": 6}, {}, {"part": 1}):
            assert "dialog_not_found" in (await result(a, **args))["content"][0]["text"]


async def test_what_is_not_there_is_named(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        holds(a, None)
        assert "message_not_found" in (await result(a))["content"][0]["text"]
        holds(a, SimpleNamespace(file=None))
        assert "no_file" in (await result(a))["content"][0]["text"]
        assert "dialog_not_found" in (await result(a, chat_id=999))["content"][0]["text"]


async def test_other_agents_and_the_oauth_path_have_no_files(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("other")
        assert (await call(a, "telegram_file", agent="other", **OWN)).status_code == 403
        assert (await a.private.post("/hub/file", json=OWN, headers={
            "X-Internal-Secret": INTERNAL, "X-Vera-Hub-Agent": "other"})).status_code == 403
        assert (await a.private.post("/duet/file", json=OWN, headers={
            "Authorization": "Bearer any"})).status_code == 403
