"""Личный WhatsApp в MCP: читают только Дуэт и DOT, отправка через проверку карточки, одна попытка."""
from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from test_outbound_sends import card, journal
from vera_mcp import room_outgoing_tool, whatsapp_send
from vera_mcp.whatsapp_read_tool import room_whatsapp
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.events import whatsapp as repo
from vera_shared.office.outbound_message import SendRefused
from vera_shared.room import privacy
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MINE, OTHER = "wa:" + "a" * 24, "wa:" + "b" * 24
PEER, GROUP = "628000000202@s.whatsapp.net", "120363000000000077@g.us"
MSG, GROUP_MSG = "3EB0C767D26A1B2C3D4E", "AC5F0B7E11D2A3948C6655E0F1A2B3C4"
HEART = "❤️"
REACT = f"{MINE}/{PEER}/react/{MSG}"
RID, RID2 = "req-0001-aaaa", "req-0002-bbbb"


async def message(account, chat, ident, text, minutes, *, group=False, title=None, mine=False, status="done"):
    sender = "628000000909@s.whatsapp.net" if mine else "628000000202@s.whatsapp.net"
    async with get_session() as db:
        db.add(EventRow(
            source="whatsapp", source_event_id=repo.event_id(account, chat, ident), account=account,
            content_text=f"Author: Лан [counterparty]\nChat: {title}\nDirection: received\n---\n{text}",
            occurred_at=utc_naive_now() - timedelta(minutes=minutes), triage_status=status,
            metadata_={"chat_id": chat, "chat_title": title or chat, "chat_type": "group" if group else "private",
                       "message_id": ident, "from_me": mine, "sender_id": sender, "sender_name": "Лан"}))


@pytest_asyncio.fixture
async def wa(sqlite_db, monkeypatch):
    """Приёмник на заглушке: настоящего сокета и WhatsApp нет."""
    state = SimpleNamespace(ready=True, answer={"result": "sent", "message_id": "OUT1"}, sent=[], reactions={})

    def receiver(request):
        body = json.loads(request.content)
        route = request.url.path
        if route == "/ready":
            return httpx.Response(200, json={"ready": state.ready and body == {"account": MINE}})
        if route == "/accounts":
            return httpx.Response(200, json={"accounts": [{"account": MINE, "state": "connected"}]})
        if route == "/reactions":
            return httpx.Response(200, json={"reactions": state.reactions})
        state.sent.append(body)
        if isinstance(state.answer, Exception):
            raise state.answer
        return httpx.Response(200, json=state.answer)

    async def profile(_, handle):
        return {"session": {"d": "DOT", "u": "Duet", "c": "dev"}.get(handle)}

    monkeypatch.setenv("WA_SEND_SOCKET", "/fixture/send.sock")
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *, uds: httpx.MockTransport(receiver))
    monkeypatch.setattr(room_outgoing_tool, "instance_profile", profile)
    monkeypatch.setattr(privacy, "instance_profile", profile)
    await message(MINE, PEER, MSG, "первое", 30, title="Лан")
    await message(MINE, PEER, "M2", "второе", 20, mine=True)
    await message(MINE, GROUP, GROUP_MSG, "в группе", 10, group=True, title="Соседи")
    await message(OTHER, PEER, "M9", "другой аккаунт", 5, title="Лан")
    await message(MINE, PEER, "H1", "скрытое", 1, title="Лан", status="hidden")
    return state


def ctx(agent):
    return SimpleNamespace(request_context=SimpleNamespace(request=SimpleNamespace(scope={"mcp_client": agent})))


def read(action, agent="claude-duet", instance="u", **args):
    return room_whatsapp(action, ctx(agent), instance=instance, **args)


def step(name, task_id, agent="claude-duet", instance="u", recipient=REACT, text=HEART, request_id=RID):
    return room_outgoing_tool.room_task_outgoing(
        task_id, name, "whatsapp", recipient, text, ctx(agent), to="Лан", instance=instance, request_id=request_id)


async def checked(task_id=None, **args):
    task_id = task_id or await card()
    assert (await step("prepare", task_id, **args))["check_enough"]
    await step("ok", task_id, "dot", "d", **args)
    return task_id


@pytest.mark.parametrize("agent,instance", [("claude", "c"), ("dot", "c"), ("dot", None), ("codex", None), ("pm", "c")])
async def test_others_neither_read_nor_send(wa, agent, instance):
    for action in ("status", "chats", "history", "message"):
        with pytest.raises(ToolError, match="not_allowed"):
            await read(action, agent, instance, account=MINE, chat_id=PEER, message_id=MSG)
    task_id = await card()
    for name in ("prepare", "show", "ok", "start"):
        with pytest.raises(ToolError, match="not_allowed"):
            await step(name, task_id, agent, instance)
    assert wa.sent == [] and await journal(task_id) == []


@pytest.mark.parametrize("agent,instance", [("claude-duet", "u"), ("dot", "d")])
async def test_chats_history_and_one_message(wa, agent, instance):
    assert (await read("status", agent, instance))["accounts"][0]["account"] == MINE
    chats = (await read("chats", agent, instance))["chats"]
    assert [(c["account"], c["chat_id"], c["title"], c["messages"]) for c in chats] == [
        (OTHER, PEER, "Лан", 1), (MINE, GROUP, "Соседи", 1), (MINE, PEER, "Лан", 2)]
    assert [c["chat_id"] for c in (await read("chats", agent, instance, query="Сосед"))["chats"]] == [GROUP]
    assert (await read("chats", agent, instance, query="%"))["chats"] == []
    wa.reactions = {repo.event_id(MINE, PEER, MSG): [{"sender_id": PEER, "emoji": "👍", "from_me": False}]}
    history = (await read("history", agent, instance, account=MINE, chat_id=PEER))["messages"]
    assert [(m["message_id"], m["text"], m["from_me"]) for m in history] == [
        ("M2", "второе", True), (MSG, "первое", False)]
    assert history[1]["reactions"][0]["emoji"] == "👍" and history[0]["reactions"] == []
    older = await read("history", agent, instance, account=MINE, chat_id=PEER, message_id="M2")
    assert [m["message_id"] for m in older["messages"]] == [MSG]
    one = await read("message", agent, instance, account=MINE, chat_id=GROUP, message_id=GROUP_MSG)
    assert one["messages"][0]["text"] == "в группе" and one["messages"][0]["message_id"] == GROUP_MSG


async def test_foreign_ids_are_not_found_and_the_audit_has_no_words(wa):
    for args in ({"account": OTHER, "chat_id": PEER, "message_id": MSG}, {"account": MINE, "chat_id": GROUP, "message_id": MSG},
                 {"account": MINE, "chat_id": PEER, "message_id": "H1"}):
        with pytest.raises(ToolError, match="message_not_found"):
            await read("message", **args)
    with pytest.raises(ToolError, match="chat_not_found"):
        await read("history", account=OTHER, chat_id=GROUP)
    await read("chats", query="Соседи")
    async with get_session() as db:
        rows = (await db.scalars(select(McpAuditRow).where(McpAuditRow.tool == "room_whatsapp"))).all()
    assert len(rows) == 5 and all(set(r.args) == {"action"} and r.target_id is None for r in rows)


async def test_an_offline_receiver_leaves_reading_and_says_reactions_are_unknown(wa, monkeypatch):
    async def offline(*_):
        raise httpx.ConnectError("x")
    monkeypatch.setattr(whatsapp_send, "ask", offline)
    answer = await read("history", account=MINE, chat_id=PEER)
    assert len(answer["messages"]) == 2 and answer["messages"][0]["reactions"] is None and answer["reactions_note"]
    assert (await read("status")) == {"ok": False, "accounts": None}


async def test_a_reaction_is_sent_once_and_read_back(wa):
    task_id = await card()
    await step("prepare", task_id)
    with pytest.raises(SendRefused, match="check_required"):
        await step("start", task_id)
    with pytest.raises(SendRefused, match="author_cannot_check"):
        await step("ok", task_id)
    await step("ok", task_id, "dot", "d")
    wa.answer = {"result": "sent", "message_id": "OUT1", "reaction": HEART}
    done = await step("start", task_id)
    assert (done["step"], done["receipt"], done["reaction"]) == ("sent", "OUT1", HEART)
    again = await step("start", task_id)
    assert again["duplicate"] and again["receipt"] == "OUT1"
    assert wa.sent == [{"account": MINE, "chat": PEER, "mode": "react", "text": HEART,
                        "target": {"id": MSG, "from_me": False, "sender": "628000000202@s.whatsapp.net"}}]
    stored = json.dumps([[e.text, e.data] for e in await journal(task_id)], ensure_ascii=False)
    assert "Лан, WhatsApp" in stored
    assert not any(word in stored for word in (HEART, PEER, MSG, MINE))


async def test_change_and_removal_are_separate_requests(wa):
    task_id = await checked()
    await step("start", task_id)
    for text, rid, sent in (("👍", RID2, "👍"), ("remove", "req-0003-cccc", ""), (HEART, "req-0004-dddd", HEART)):
        await checked(task_id, text=text, request_id=rid)
        await step("start", task_id, text=text, request_id=rid)
        assert wa.sent[-1]["text"] == sent
    with pytest.raises(SendRefused, match="whatsapp_same_text_already_sent"):
        await step("prepare", task_id, request_id=None)
    assert len(wa.sent) == 4


async def test_text_and_reply(wa):
    task_id = await checked(recipient=f"{MINE}/{GROUP}", text="Привет")
    await step("start", task_id, recipient=f"{MINE}/{GROUP}", text="Привет")
    reply = {"recipient": f"{MINE}/{GROUP}/reply/{GROUP_MSG}", "text": "Да", "request_id": RID2}
    await checked(task_id, **reply)
    await step("start", task_id, **reply)
    assert wa.sent[0] == {"account": MINE, "chat": GROUP, "mode": "message", "text": "Привет"}
    assert wa.sent[1]["mode"] == "reply" and wa.sent[1]["target"]["text"] == "в группе"


@pytest.mark.parametrize("recipient,text,code", [
    (f"{OTHER}/{PEER}/react/{MSG}", HEART, "message_unknown"), (f"{MINE}/{GROUP}/reply/{MSG}", "Да", "message_unknown"),
    (f"{MINE}/628000000999@s.whatsapp.net", "Да", "chat_unknown"), (f"{MINE}/{PEER}/react/H1", HEART, "message_unknown"),
    (REACT, "люблю", "one_emoji"), (REACT, "ok", "one_emoji"), (f"{MINE}/status@broadcast", "Да", "recipient_must"),
    (f"{PEER}", "Да", "recipient_must"), (f"{MINE}/{PEER}/delete/{MSG}", "Да", "recipient_must")])
async def test_unknown_addresses_are_refused_before_the_card(wa, recipient, text, code):
    task_id = await card()
    with pytest.raises(SendRefused, match=code):
        await step("prepare", task_id, recipient=recipient, text=text)
    assert await journal(task_id) == [] and wa.sent == []


@pytest.mark.parametrize("answer,outcome", [
    ({"result": "rejected"}, "failed"), ({"result": "offline"}, "failed"), (httpx.ConnectError("x"), "failed"),
    ({"result": "unknown"}, "unknown"), ({}, "unknown"), (httpx.ReadTimeout("x"), "unknown")])
async def test_an_unclear_outcome_blocks_a_repeat(wa, answer, outcome):
    wa.answer = answer
    task_id = await checked()
    assert (await step("start", task_id))["step"] == outcome
    if outcome == "unknown":
        for rid in (RID, RID2):
            with pytest.raises(SendRefused, match="unknown"):
                await step("prepare", task_id, request_id=rid)
    assert len(wa.sent) == 1


async def test_no_connection_does_not_consume_the_check(wa, monkeypatch):
    task_id = await checked()
    wa.ready = False
    with pytest.raises(SendRefused, match="nothing_sent"):
        await step("start", task_id)
    wa.ready = True
    monkeypatch.delenv("WA_SEND_SOCKET")
    with pytest.raises(SendRefused, match="nothing_sent"):
        await step("start", task_id)
    assert wa.sent == [] and "started" not in [e.data["send"]["step"] for e in await journal(task_id)]
    monkeypatch.setenv("WA_SEND_SOCKET", "/fixture/send.sock")
    assert (await step("start", task_id))["step"] == "sent"
