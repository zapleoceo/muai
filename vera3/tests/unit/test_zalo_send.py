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


def step(name, task_id, agent="claude", instance="c", recipient=WHOM, text=TEXT, request_id=None):
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": agent})))
    return room_outgoing_tool.room_task_outgoing(
        task_id, name, "zalo", recipient, text, ctx, to="Лан", instance=instance, request_id=request_id)


async def checked(task_id=None, request_id=None, text=TEXT):
    task_id = task_id or await card()
    assert (await step("prepare", task_id, request_id=request_id, text=text))["check_enough"]
    await step("ok", task_id, "dot", "d", request_id=request_id, text=text)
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
    with pytest.raises(SendRefused, match="request_id"):
        await step("start", task_id)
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


RID, RID2 = "req-0001-aaaa", "req-0002-bbbb"


async def test_the_same_request_id_returns_sent_without_a_second_send(zalo):
    task_id = await checked(request_id=RID)
    assert (await step("start", task_id, request_id=RID))["step"] == "sent"
    before = len(await journal(task_id))
    for name in ("prepare", "start"):
        again = await step(name, task_id, request_id=RID)
        assert again["step"] == "sent" and again["duplicate"]
    assert len(zalo.sent) == 1 and len(await journal(task_id)) == before


async def test_a_repeat_by_another_actor_or_with_another_text_is_refused(zalo):
    task_id = await checked(request_id=RID)
    await step("start", task_id, request_id=RID)
    for name, agent, instance in (("prepare", "dot", "d"), ("start", "dot", "d"), ("ok", "dot", "d")):
        with pytest.raises(SendRefused):
            await step(name, task_id, agent, instance, request_id=RID)
    for name in ("prepare", "start"):
        with pytest.raises(SendRefused, match="request_id_reused"):
            await step(name, task_id, request_id=RID, text="Другой текст")
    other = await card("c2")
    assert other != task_id
    with pytest.raises(SendRefused):
        await step("start", other, request_id=RID)
    assert len(zalo.sent) == 1


async def test_a_new_request_with_the_same_text_needs_its_own_id_and_check(zalo):
    task_id = await checked(request_id=RID)
    await step("start", task_id, request_id=RID)
    with pytest.raises(SendRefused, match="pass_new_request_id"):
        await step("prepare", task_id)
    assert (await step("prepare", task_id, request_id=RID2))["check_enough"]
    with pytest.raises(SendRefused, match="check_required"):
        await step("start", task_id, request_id=RID2)
    await step("ok", task_id, "dot", "d", request_id=RID2)
    assert (await step("start", task_id, request_id=RID2))["step"] == "sent"
    assert len(zalo.sent) == 2
    assert (await step("start", task_id, request_id=RID))["duplicate"] and len(zalo.sent) == 2


async def test_a_legacy_client_keeps_its_first_cycle(zalo):
    task_id = await checked()
    with pytest.raises(SendRefused, match="check_required"):
        await step("start", task_id, request_id=RID)
    assert (await step("start", task_id))["step"] == "sent"
    with pytest.raises(SendRefused, match="pass_new_request_id"):
        await step("prepare", task_id)
    assert len(zalo.sent) == 1


async def test_parallel_starts_send_once(zalo):
    task_id = await checked(request_id=RID)
    results = await asyncio.gather(*(step("start", task_id, request_id=RID) for _ in range(4)),
                                   return_exceptions=True)
    assert len(zalo.sent) == 1
    assert sum(r.get("step") == "sent" and not r.get("duplicate") for r in results if isinstance(r, dict)) == 1
    assert all(isinstance(r, (dict, SendRefused)) for r in results)


async def test_prepare_crossing_start_cannot_open_a_second_send(zalo):
    task_id = await checked(request_id=RID)
    results = await asyncio.gather(
        step("start", task_id, request_id=RID), step("prepare", task_id, request_id=RID2),
        step("prepare", task_id, request_id=RID), return_exceptions=True)
    steps = [e.data["send"]["step"] for e in await journal(task_id)]
    assert len(zalo.sent) <= 1 and steps.count("started") == len(zalo.sent)
    with pytest.raises(SendRefused):
        await step("start", task_id, request_id=RID2)
    assert len(zalo.sent) <= 1
    assert not any(isinstance(r, Exception) and not isinstance(r, SendRefused) for r in results)


async def test_unknown_is_not_lifted_by_a_second_request_id(zalo):
    zalo.answer = {"result": "unknown"}
    task_id = await checked(request_id=RID)
    assert (await step("start", task_id, request_id=RID))["step"] == "unknown"
    for rid in (RID, RID2):
        with pytest.raises(SendRefused, match="unknown"):
            await step("prepare", task_id, request_id=rid)
    assert len(zalo.sent) == 1


async def test_a_sent_request_answers_from_the_journal_even_offline(zalo, monkeypatch):
    task_id = await checked(request_id=RID)
    assert (await step("start", task_id, request_id=RID))["step"] == "sent"
    before = len(await journal(task_id))
    zalo.ready = False
    for offline in (lambda: None, lambda: monkeypatch.delenv("ZALO_SEND_SOCKET")):
        offline()
        for name in ("prepare", "start"):
            again = await step(name, task_id, request_id=RID)
            assert again["step"] == "sent" and again["duplicate"]
        with pytest.raises(SendRefused, match="only_author_sends"):
            await step("start", task_id, "dot", "d", request_id=RID)
    assert len(zalo.sent) == 1 and len(await journal(task_id)) == before


async def test_a_new_request_checks_readiness_before_started(zalo):
    task_id = await checked(request_id=RID)
    zalo.ready = False
    with pytest.raises(SendRefused, match="zalo_not_connected"):
        await step("start", task_id, request_id=RID)
    steps = [e.data["send"]["step"] for e in await journal(task_id)]
    assert "started" not in steps and zalo.sent == []
    zalo.ready = True
    assert (await step("start", task_id, request_id=RID))["step"] == "sent"


async def test_readiness_is_checked_again_inside_start(zalo, monkeypatch):
    task_id = await checked(request_id=RID)
    calls = []

    async def lost():
        calls.append(1)
        raise SendRefused("zalo_not_connected_nothing_sent")

    monkeypatch.setattr(zalo_send, "require_ready", lost)
    with pytest.raises(SendRefused, match="zalo_not_connected"):
        await step("start", task_id, request_id=RID)
    assert calls == [1] and zalo.sent == []
    assert "started" not in [e.data["send"]["step"] for e in await journal(task_id)]


async def test_parallel_prepares_return_their_own_codes(zalo):
    task_id = await card()
    rids = (RID, RID2, "req-0003-cccc")
    results = await asyncio.gather(*(step("prepare", task_id, request_id=rid) for rid in rids))
    sent = [e.data["send"] for e in await journal(task_id) if e.data["send"]["step"] == "prepared"]
    code_of = {s["request_id"]: s["code"] for s in sent}
    assert len(sent) == len(rids) == len(code_of) and len(set(code_of.values())) == len(rids)
    for rid, result in zip(rids, results, strict=True):
        assert result["confirm_code"] == code_of[rid]


async def test_a_repeated_prepare_of_one_request_keeps_its_code(zalo):
    task_id = await card()
    first = await step("prepare", task_id, request_id=RID)
    again = await step("prepare", task_id, request_id=RID)
    assert first["confirm_code"] == again["confirm_code"]
    assert len(await journal(task_id)) == 1


async def test_edge_whitespace_changes_the_request(zalo):
    waiting = await card("c2")
    await step("prepare", waiting, request_id=RID)
    with pytest.raises(SendRefused, match="request_id_reused"):
        await step("ok", waiting, "dot", "d", request_id=RID, text=f"{TEXT} ")
    task_id = await checked(request_id=RID)
    for name in ("prepare", "start"):
        with pytest.raises(SendRefused, match="request_id_reused"):
            await step(name, task_id, request_id=RID, text=f" {TEXT}\n")
    assert zalo.sent == []
    assert (await step("start", task_id, request_id=RID))["step"] == "sent"
    for name in ("prepare", "start"):
        with pytest.raises(SendRefused, match="request_id_reused"):
            await step(name, task_id, request_id=RID, text=f"{TEXT} ")
    assert zalo.sent == [{"kind": "user", "id": "202", "text": TEXT}]


async def test_legacy_digest_ignores_edge_whitespace(zalo):
    zalo.answer = {"result": "unknown"}
    task_id = await checked()
    assert (await step("start", task_id))["step"] == "unknown"
    for rid in (None, RID):
        with pytest.raises(SendRefused, match="unknown"):
            await step("prepare", task_id, request_id=rid, text=f"  {TEXT}  ")
    assert len(zalo.sent) == 1


async def test_request_id_is_for_zalo_only(sqlite_db):
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "claude"})))
    with pytest.raises(SendRefused, match="only_for_zalo"):
        await room_outgoing_tool.room_task_outgoing(
            await card(), "prepare", "email", "a", "b", ctx, request_id=RID)


async def test_unknown_stays_protected_and_other_requests_go(zalo):
    zalo.answer = {"result": "unknown"}
    task_id = await checked()
    assert (await step("start", task_id))["step"] == "unknown"
    with pytest.raises(SendRefused, match="unknown"):
        await step("prepare", task_id)
    zalo.answer = {"result": "sent", "message_id": "9"}
    again = await card("c2")
    assert not (await step("prepare", again))["check_enough"]  # чужая неясная попытка: нужно «да» владельца
    await checked(task_id, text="Другой текст")
    assert (await step("start", task_id, text="Другой текст"))["step"] == "sent"
    assert len(zalo.sent) == 2


async def test_money_waits_for_the_owner(zalo):
    assert not (await step("prepare", await card(), text="Переведи 500 долларов"))["check_enough"]
