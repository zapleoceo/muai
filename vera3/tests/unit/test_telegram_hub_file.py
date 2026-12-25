"""The hub gives Duet and DOT one original file, and only one the owner himself sent."""
from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from telegram_duet_support import SECRET as INTERNAL
from test_telegram_duet_userbot import CHAT
from test_telegram_hub import add_agent, apps, call
from vera_shared.db import duet_usage
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow

pytestmark = pytest.mark.asyncio
PDF = b"%PDF-1.7 made up"
OWN = {"chat_id": CHAT, "message_id": 5}


def message(data=PDF, mime="application/pdf", *, out=True, size=None, photo=False):
    file = SimpleNamespace(name="made-up.pdf", size=len(data) if size is None else size)
    asked = []

    async def download_media(file):
        asked.append(file)
        return data

    return SimpleNamespace(out=out, media=object(), file=file, asked=asked, download_media=download_media,
                           photo=photo, document=None if photo else SimpleNamespace(mime_type=mime))


def holds(a, found):
    async def get_messages(peer, *, ids):
        assert (peer, ids) == (CHAT, 5)
        return found

    a.telegram.get_messages = get_messages


async def result(a, agent="dot", **args):
    return (await call(a, "telegram_file", agent=agent, **{**OWN, **args})).json()["result"]


async def test_the_original_comes_back_as_a_native_block(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        for agent in ("dot", "claude-duet"):
            await add_agent(agent)
        holds(a, message())
        for agent in ("dot", "claude-duet"):
            got = await result(a, agent)
            assert got["structuredContent"] == {**OWN, "name": "made-up.pdf", "mime": "application/pdf",
                                                "size": len(PDF)}
            assert base64.b64decode(got["content"][1]["resource"]["blob"]) == PDF
        holds(a, message(b"\xff\xd8\xff", photo=True))
        picture = (await result(a))["content"][1]
        assert (picture["type"], picture["mimeType"]) == ("image", "image/jpeg")
        holds(a, message("Привет".encode(), "text/plain"))
        assert (await result(a))["content"][1]["text"] == "Привет"
        async with get_session() as db:
            rows = list(await db.scalars(select(McpAuditRow).where(McpAuditRow.tool == "file")))
        assert [(r.target_id, r.after, r.status) for r in rows] == [(CHAT, {"message_id": 5}, "done")] * 4
        assert "made-up" not in str([(r.args, r.after) for r in rows])


@pytest.mark.parametrize("found,reason", [
    (message(out=False), "not_sent_by_owner"), (None, "message_not_found"),
    (message(mime="application/x-msdownload"), "file_type_not_allowed"),
    (message(size=5 * 1024 * 1024 + 1), "file_too_large"), (message(size=0), "file_size_unknown")])
async def test_everything_else_is_refused_before_the_download(monkeypatch, sqlite_db, found, reason):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        holds(a, found)
        got = await result(a)
        assert got["isError"] is True and reason in got["content"][0]["text"]
        assert found is None or not found.asked


async def test_a_dialog_the_owner_does_not_have_is_refused(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        got = await result(a, chat_id=999)
        assert got["isError"] is True and "dialog_not_found" in got["content"][0]["text"]


async def test_the_hour_has_a_limit(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("dot")
        holds(a, message())
        monkeypatch.setattr(duet_usage, "FILES_PER_HOUR", 1)
        assert not (await result(a)).get("isError")
        assert "file_limit_per_hour" in (await result(a))["content"][0]["text"]


async def test_other_agents_and_the_oauth_path_have_no_files(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as a:
        await add_agent("other")
        found = message()
        holds(a, found)
        assert (await call(a, "telegram_file", agent="other", **OWN)).status_code == 403
        assert (await a.private.post("/hub/file", json=OWN, headers={
            "X-Internal-Secret": INTERNAL, "X-Vera-Hub-Agent": "other"})).status_code == 403
        assert (await a.private.post("/duet/file", json=OWN, headers={
            "Authorization": "Bearer any"})).status_code == 403
        assert not found.asked
