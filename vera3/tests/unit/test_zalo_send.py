"""Отправка в личный Zalo: только через проверку карточки, одна попытка, честный итог."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from test_outbound_sends import card, journal
from vera_mcp import room_outgoing_tool, zalo_send
from vera_shared.office.outbound_message import SendRefused

pytestmark = pytest.mark.asyncio
WHOM, TEXT = "user:202", "Привет! Встреча в 10:00."


@pytest.fixture
def zalo(sqlite_db, monkeypatch):
    """Приёмник на заглушке: настоящего сокета и Zalo нет."""
    state = SimpleNamespace(ready=True, answer={"result": "sent", "message_id": "9"}, sent=[])

    def receiver(request):
        if request.url.path == "/ready":
            return httpx.Response(200, json={"ready": state.ready})
        state.sent.append(json.loads(request.content))
        if isinstance(state.answer, Exception):
            raise state.answer
        return httpx.Response(200, json=state.answer)

    async def profile(_, handle):
        return {"session": {"d": "DOT", "c": "dev"}[handle]}

    monkeypatch.setenv("ZALO_SEND_SOCKET", "/fixture/send.sock")
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *, uds: httpx.MockTransport(receiver))
    monkeypatch.setattr(room_outgoing_tool, "instance_profile", profile)
    return state


def step(name, task_id, agent="claude", instance="c", recipient=WHOM, text=TEXT):
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": agent})))
    return room_outgoing_tool.room_task_outgoing(
        task_id, name, "zalo", recipient, text, ctx, to="Лан", instance=instance)


async def checked():
    task_id = await card()
    assert (await step("prepare", task_id))["check_enough"]
    await step("ok", task_id, "dot", "d")
    return task_id


async def test_nothing_leaves_without_a_check(zalo):
    task_id = await card()
    with pytest.raises(SendRefused, match="check_required"):
        await step("start", task_id)
    await step("prepare", task_id)
    with pytest.raises(SendRefused, match="check_required"):
        await step("start", task_id)
    assert zalo.sent == []


async def test_a_checked_message_is_sent_once(zalo):
    task_id = await checked()
    with pytest.raises(SendRefused, match="check_required"):
        await step("start", task_id, text="другой текст")
    assert (await step("start", task_id))["step"] == "sent"
    assert (await step("start", task_id))["duplicate"]
    assert zalo.sent == [{"kind": "user", "id": "202", "text": TEXT}]
    events = await journal(task_id)
    assert [e.data["send"]["step"] for e in events] == ["prepared", "checked", "started", "sent"]
    stored = json.dumps([[e.text, e.data] for e in events], ensure_ascii=False)
    assert "Лан, Zalo" in stored and TEXT not in stored and WHOM not in stored


@pytest.mark.parametrize("answer,outcome", [
    ({"result": "rejected", "code": -201}, "failed"), ({"result": "offline"}, "failed"),
    (httpx.ConnectError("no socket"), "failed"), ({"result": "unknown"}, "unknown"), ({}, "unknown"),
    (httpx.ReadTimeout("slow"), "unknown")])
async def test_the_outcome_is_honest_and_never_retried(zalo, answer, outcome):
    zalo.answer = answer
    task_id = await checked()
    assert (await step("start", task_id))["step"] == outcome
    assert len(zalo.sent) == 1
    if outcome == "unknown":
        with pytest.raises(SendRefused, match="unknown"):
            await step("prepare", task_id)


async def test_an_offline_receiver_does_not_spend_the_check(zalo, monkeypatch):
    task_id = await checked()
    zalo.ready = False
    with pytest.raises(SendRefused, match="zalo_not_connected"):
        await step("start", task_id)
    monkeypatch.delenv("ZALO_SEND_SOCKET")
    with pytest.raises(SendRefused, match="zalo_not_connected"):
        await step("start", task_id)
    monkeypatch.setenv("ZALO_SEND_SOCKET", "/fixture/send.sock")
    zalo.ready = True
    assert (await step("start", task_id))["step"] == "sent"


@pytest.mark.parametrize("bad", ["202", "Лан", "user:202,303", "all:1", "+84900000000"])
async def test_one_exact_chat_only(zalo, bad):
    with pytest.raises(SendRefused, match="zalo_recipient"):
        await step("prepare", await card(), recipient=bad)
    with pytest.raises(SendRefused):
        zalo_send.recipient_of(bad)


async def test_a_repeat_of_a_sent_request_returns_the_result(zalo):
    task_id = await checked()
    await step("start", task_id)
    before = len(await journal(task_id))
    for name, agent, instance in (("prepare", "claude", "c"), ("ok", "dot", "d"), ("start", "claude", "c")):
        again = await step(name, task_id, agent, instance)
        assert again["step"] == "sent" and again["duplicate"]
    assert len(zalo.sent) == 1 and len(await journal(task_id)) == before


async def test_parallel_repeats_send_once(zalo):
    task_id = await checked()
    results = await asyncio.gather(*(step("start", task_id) for _ in range(4)), return_exceptions=True)
    assert len(zalo.sent) == 1
    assert sum(r.get("step") == "sent" and not r.get("duplicate") for r in results if isinstance(r, dict)) == 1
    assert all(isinstance(r, (dict, SendRefused)) for r in results)


async def test_unknown_stays_protected_and_other_requests_go(zalo):
    zalo.answer = {"result": "unknown"}
    task_id = await checked()
    assert (await step("start", task_id))["step"] == "unknown"
    with pytest.raises(SendRefused, match="unknown"):
        await step("prepare", task_id)
    zalo.answer = {"result": "sent", "message_id": "9"}
    other = await checked()
    assert (await step("start", other))["step"] == "sent"
    assert (await step("prepare", await card(), text="Другой текст"))["check_enough"]
    assert len(zalo.sent) == 2


async def test_money_waits_for_the_owner(zalo):
    assert not (await step("prepare", await card(), text="Переведи 500 долларов"))["check_enough"]
