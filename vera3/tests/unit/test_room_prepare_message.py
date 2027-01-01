"""The preview runs without a transport. Delivery tests use the existing in-memory receiver fixtures."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError
from room_rpc_kit import enrolled_instance
from test_mcp_room_auth import (
    ROOM_CLAUDE,
    _auth,
    _rpc,
    room_client,  # noqa: F401
)
from test_outbound_sends import card, journal
from test_whatsapp_send import (
    MINE,
    PEER,
    ctx,
    wa,  # noqa: F401
)
from test_whatsapp_send import step as wa_step
from test_zalo_send import (
    WHOM,
    zalo,  # noqa: F401
)
from test_zalo_send import step as zalo_step
from vera_mcp.room_caller import Caller, calling_as
from vera_mcp.room_outgoing_tool import room_task_outgoing
from vera_mcp.room_prepare_message import ChartItem, room_task_prepare_message
from vera_shared import outgoing_editor
from vera_shared.office.outbound_message import message_digest, request_fingerprint
from vera_shared.room import privacy

pytestmark = pytest.mark.asyncio
RID = "preview-unit-01"
URL = "https://example.org/sample?a=1&b=2"
LINK = f"[План встречи]({URL})"
DATA = [ChartItem(label="Март, шт.", value=4), ChartItem(label="Апрель, шт.", value=8)]


async def preview(task_id, channel, text, *, audience="public", purpose="report", reader=True, **kwargs):
    agent = "claude-duet" if reader else "claude"
    with calling_as(Caller(agent, "local", {}, reader, 0)):
        return await room_task_prepare_message(task_id, channel, audience, purpose, text, ctx(agent), **kwargs)


async def test_two_email_bodies_and_figures_without_a_delivery(sqlite_db):
    key = await card()
    shown = await preview(key, "email", LINK, subject="Встреча", chart_items=DATA, recipient_name="Лан")
    assert shown["ready"] and shown["locked"] and shown["subject"] == "Встреча"
    assert "План встречи" in shown["plain"] and "https:" not in shown["plain"]
    assert "<table " in shown["html"] and 'href="https://example.org/sample?a=1&amp;b=2"' in shown["html"]
    assert all("Апрель, шт." in shown[k] for k in ("html", "plain"))
    assert "Лан" not in shown["text"] and shown["recipient_name"] == "Лан"
    assert await journal(key) == []
    with pytest.raises(ToolError, match="тему"):
        await preview(key, "email", "Письмо")


async def test_registered_tool_accepts_numbers_and_rejects_multiline_headers(room_client):  # noqa: F811
    key = await card()
    async with room_client() as client:
        args = {"task_id": key, "channel": "email", "text": LINK, "subject": "План", "audience": "team",
                "purpose": "report", "instance": await enrolled_instance(client, ROOM_CLAUDE),
                "chart_items": [item.model_dump() for item in DATA]}
        req = _rpc("tools/call", {"name": "room_task_prepare_message", "arguments": args})
        result = (await client.post("/mcp", json=req, headers=_auth(ROOM_CLAUDE))).json()["result"]
        assert result["structuredContent"]["figures"] == "chart", result
        args["subject"] = "Две\nстроки"
        error = (await client.post("/mcp", json=req, headers=_auth(ROOM_CLAUDE))).json()["result"]
        assert error["isError"]
    assert await journal(key) == []


async def test_locked_mail_preserves_the_approved_html_and_derives_readable_plain(sqlite_db):
    key = await card()
    shown = await preview(key, "email", "Отчёт\n" + LINK, subject="Встреча", chart_items=DATA)
    again = await preview(key, "email", shown["html"], subject="Встреча", locked=True)
    assert again["html"] == again["text"] == shown["html"]
    assert "Отчёт\nПлан встречи" in again["plain"] and "Апрель, шт. — 8" in again["plain"]
    assert "<table" not in again["plain"] and again["links"] == shown["links"]
    with pytest.raises(ToolError, match="график"):
        await preview(key, "email", shown["html"], subject="Встреча", locked=True, chart_items=DATA)


async def test_ai_is_opt_in_and_takes_neither_address_nor_display_name(sqlite_db, monkeypatch):
    key = await card()
    edit = AsyncMock(return_value="Подготовлено.")
    monkeypatch.setattr(outgoing_editor, "edit", edit)
    for kwargs in ({}, {"ai": True, "audience": "owner"}, {"ai": True, "audience": "external"},
                   {"locked": True, "ai": True}):
        assert (await preview(key, "threads", "Встреча", **kwargs))["text"] == "Встреча"
    for channel in ("zalo", "whatsapp"):
        await preview(key, channel, "Встреча", ai=True)
    edit.assert_not_awaited()
    await preview(key, "threads", "Встреча", ai=True, recipient_name="Лан")
    edit.assert_awaited_once_with("Встреча", channel="threads", audience="public", purpose="report", markup="plain")
    await privacy.mark_card(room="main", task_id=key, personal=True, agent="claude-duet")
    await preview(key, "threads", "Встреча", ai=True, anonymized=True)
    assert (await preview(key, "threads", "Встреча", reader=False))["text"] == "Встреча"
    with pytest.raises(ToolError, match="not_allowed"):
        await preview(key, "whatsapp", "Встреча", reader=False)
    edit.assert_awaited_once()


async def test_plain_links_are_preserved_as_fields_and_never_silently_lost(zalo):  # noqa: F811
    key = await card()
    shown = await preview(key, "zalo", LINK)
    assert not shown["ready"] and shown["text"] == "План встречи"
    assert shown["links"] == [{"label": "План встречи", "url": URL}] and "links" in shown["warning"]
    with pytest.raises(ToolError, match="ссылки"):
        await zalo_step("start", key, text=LINK)
    assert not zalo.sent and await journal(key) == []


async def test_limits_keep_the_complete_text_and_use_labels_when_space_is_short(sqlite_db):
    key = await card()
    shown = await preview(key, "threads", "а" * 457, chart_items=DATA)
    assert shown["ready"] and shown["figures"] == "labels" and "Апрель, шт. — 8" in shown["text"]
    assert (await preview(key, "threads", "Отчёт", chart_items=DATA[:1]))["figures"] == "labels"
    assert "figures" not in await preview(key, "threads", "Успели за 2 дня из 5.")
    for mode, source in (("threads", "а" * 501), ("instagram", "а" * 2201),
                         ("telegram_user", "🌿" * 1751), ("telegram_bot", "🌿" * 2049),
                         ("whatsapp", "🌿" * 10001), ("zalo", "а" * 66000)):
        result = await preview(key, mode, source)
        assert not result["ready"] and result["warning"] and result["text"] == source
    assert not (await preview(key, "telegram_user", "🌿" * 513, caption=True))["ready"]
    assert (await preview(key, "telegram_bot", "<b>" + "🌿" * 2048 + "</b>"))["ready"]
    assert (await preview(key, "telegram_user", LINK))["ready"]
    with pytest.raises(ValidationError):
        ChartItem(label="Март", value=float("nan"))


async def test_locked_text_and_existing_approval_survive_repeated_start(zalo):  # noqa: F811
    key = await card()
    original = "  <b>Черновик</b>  "
    assert (await preview(key, "zalo", original, locked=True))["text"] == original
    await room_task_outgoing(key, "prepare", "zalo", WHOM, original, ctx("claude"), locked=True,
                             instance="c", request_id=RID)
    await zalo_step("ok", key, "dot", "d", text=original, request_id=RID)
    await zalo_step("start", key, text=original, request_id=RID)
    assert (await zalo_step("start", key, text=original, request_id=RID))["duplicate"]
    assert [item["text"] for item in zalo.sent] == [original]


async def test_new_zalo_request_signs_the_rendered_text_and_preserves_the_recipient(zalo):  # noqa: F811
    key = await card()
    for _ in range(2):
        await zalo_step("start", key, text="<b>Текст</b>", request_id=RID)
    assert zalo.sent == [{"kind": "user", "id": "202", "text": "Текст"}]
    for event in await journal(key):
        assert event.data["send"]["digest"] == message_digest("zalo", WHOM, "Текст")
        assert event.data["send"]["fingerprint"] == request_fingerprint("zalo", WHOM, "Текст")


async def test_whatsapp_prepares_once_with_no_network_editor(wa, monkeypatch):  # noqa: F811
    key = await card()
    edit = AsyncMock()
    monkeypatch.setattr(outgoing_editor, "edit", edit)
    with pytest.raises(ToolError, match="not_allowed"):
        await preview(key, "whatsapp", "План", reader=False)
    for _ in range(2):
        await wa_step("start", key, recipient=f"{MINE}/{PEER}", text="<b>Текст</b>")
    assert [x["text"] for x in wa.sent] == ["*Текст*"]
    assert wa.sent[0]["chat"] == PEER
    edit.assert_not_awaited()


async def test_oversized_or_unattached_text_never_starts(wa):  # noqa: F811
    key = await card()
    for text in ("🌱" * 10001, LINK, "www.example.org"):
        with pytest.raises(ToolError):
            await wa_step("start", key, recipient=f"{MINE}/{PEER}", text=text)
    assert not wa.sent and await journal(key) == []
