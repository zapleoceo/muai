"""A genuine receiver must still get a real, exclusive Vera offer before work."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot_telegram import dispatcher, help_worker
from vera_mcp.room_handoff_tools import room_task_handoff_accept
from vera_shared.db.engine import get_session
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room import handoff, tasks
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.fast_receive import receive_state
from vera_shared.voice_help.nbu_rate import KYIV, _parse
from voice_help_kit import ROOM, Recorder, messages_in, queue_row

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("sqlite_db")]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", ROOM)
    monkeypatch.setenv("VOICE_HELP_ROOM", ROOM)


async def open_voice(suffix: str, *, guard: str = "own", instruction: str = "",
                     explicit: bool = False) -> str:
    cmd = f"vc-{suffix}"
    task = f"help-{cmd}"
    await tasks.open_task(room=ROOM, task_id=task, agent="vera", title="synthetic",
                          project="Vera", priority=0, paths=None, auto_pickup=True,
                          refs=[{"kind": "voice_command", "ref": cmd}, *(
                              [{"kind": "source", "ref": "result_recipient: dot"}] if explicit else [])])
    async with get_session() as s:
        s.add(VoiceCommandRow(command_id=cmd, task_id=task, spoken_at=utc_naive_now(),
                              source={"guard": guard, "guard_version": 2}, confidence=0.99,
                              instruction=instruction, kind="command"))
    return task


def receive(task: str, actor: str = "dot", offer_id: str | None = None):
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": actor})))
    return room_task_handoff_accept(task, ctx, ROOM, session="voice-worker",
                                    receive_voice_dispatch=True, offer_id=offer_id)


async def offered_voice(suffix: str) -> str:
    task = await open_voice(suffix)
    assert await dispatcher.dispatch_one()
    assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    return task


@pytest.mark.parametrize("legacy_client", [False, True])
async def test_ready_before_dispatch_one_call_gets_real_offer(sqlite_db, legacy_client):
    task = await open_voice("a")
    assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_dispatch"
    assert not await messages_in(ROOM)
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "dot"})))
    active = asyncio.create_task(room_task_handoff_accept(
        task, ctx, ROOM, session="voice-dispatch-fast") if legacy_client else receive(task))
    try:
        for _ in range(15):
            await dispatcher.dispatch_one()
            await asyncio.sleep(0.1)
            if active.done():
                break
        result = await asyncio.wait_for(active, timeout=3)
    finally:
        active.cancel()
    assert result["ok"] and result["task"]["lease_holder"] == "dot"
    assert result["task"]["fencing_token"] == 2
    assert await receive(task) == {"ok": False, "state": "already_taken"}
    assert len([m for m in await messages_in(ROOM) if m.status == "ack"]) == 1


async def test_dispatch_number_is_accepted_as_the_live_offer(sqlite_db):
    task = await offered_voice("a")
    result = await receive(task, offer_id=f"dispatch-{task}")
    assert result["ok"] and result["task"]["lease_holder"] == "dot"


async def test_foreign_offer_number_is_still_refused(sqlite_db):
    task = await offered_voice("a")
    with pytest.raises(handoff.HandoffError):
        await receive(task, offer_id="dispatch-help-vc-other")


async def test_other_task_does_not_wait_for_first_to_finish(sqlite_db):
    first, second = await open_voice("a"), await open_voice("b")
    for _ in range(2):
        assert await dispatcher.dispatch_one()
    for task in (first, second):
        for _ in range(2):
            assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_offer"
    for _ in range(2):
        assert await dispatcher.dispatch_one()
    for task in (first, second):
        assert (await receive(task))["task"]["lease_holder"] == "dot"
    assert len([m for m in await messages_in(ROOM) if m.status == "ack"]) == 2


async def test_wrong_actor_or_unverified_source_never_ack(sqlite_db):
    task = await open_voice("forged", guard="unknown")
    await dispatcher.dispatch_one()
    for actor in ("claude", "dot"):
        with pytest.raises(handoff.HandoffError):
            await receive(task, actor)
        ctx = SimpleNamespace(request_context=SimpleNamespace(
            request=SimpleNamespace(scope={"mcp_client": actor})))
        with pytest.raises(handoff.HandoffError):
            await room_task_handoff_accept(task, ctx, ROOM, session="voice-dispatch-fast")
    assert not [m for m in await messages_in(ROOM) if m.status == "ack"]


async def test_forged_address_or_missing_authoritative_dispatch_does_not_ack(sqlite_db):
    from vera_shared.room.messages import post_message

    task = await open_voice("w")
    await tasks.claim(room=ROOM, task_id=task, agent="vera", lease_seconds=600)
    await post_message(room=ROOM, task_id=task, message_id=f"dispatch-{task}",
                       from_agent="claude", to_agent="dot", status="request", body="not Vera")
    assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_dispatch"
    assert not [m for m in await messages_in(ROOM) if m.status == "ack"]


async def test_manual_accept_still_requires_an_offer(sqlite_db):
    task = await open_voice("manual")
    assert await dispatcher.dispatch_one()
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "dot"})))
    with pytest.raises(handoff.HandoffError, match="no pending"):
        await room_task_handoff_accept(task, ctx, ROOM)
    assert not [m for m in await messages_in(ROOM) if m.status == "ack"]


@pytest.mark.parametrize(("final", "state"), [("done", "already_completed"), ("blocked", "not_runnable")])
async def test_late_wake_after_winner_release(final, state, sqlite_db):
    tid = await open_voice("late")
    assert await dispatcher.dispatch_one()
    assert await receive_state(room=ROOM, task_id=tid, actor="dot") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    winner = (await receive(tid))["task"]
    await tasks.release(room=ROOM, task_id=tid, agent="dot",
                        fencing_token=winner["fencing_token"], status=final, note="synthetic")
    assert await receive(tid) == {"ok": False, "state": state}
    assert len([m for m in await messages_in(ROOM) if m.status == "ack"]) == 1


async def test_winner_releases_between_offer_read_and_accept(sqlite_db, monkeypatch):
    tid = await open_voice("fast-finish")
    assert await dispatcher.dispatch_one()
    assert await receive_state(room=ROOM, task_id=tid, actor="dot") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    accept = handoff.accept

    async def finish_before_late_accept(**kwargs):
        real = await accept(**kwargs)
        await tasks.release(room=ROOM, task_id=tid, agent="dot", status="done",
                            fencing_token=real["fencing_token"], note="synthetic")
        return await accept(**kwargs)

    monkeypatch.setattr(handoff, "accept", finish_before_late_accept)
    assert await receive(tid) == {"ok": False, "state": "already_completed"}
    ack = [m for m in await messages_in(ROOM) if m.status == "ack"]
    assert len(ack) == 1 and ack[0].in_reply_to == f"dispatch-{tid}"


PUBLIC_QUESTION = "Какой сегодня актуальный курс гривны к доллару?"


def _voice_clock(monkeypatch):
    now = [utc_naive_now()]
    monkeypatch.setattr(dispatcher, "utc_naive_now", lambda: now[0])
    monkeypatch.setattr(dispatcher.random, "uniform", lambda a, b: 1.0)
    return now


async def test_public_voice_without_dot_ack_switches_to_duet_and_accepts_once(sqlite_db, monkeypatch):
    now = _voice_clock(monkeypatch)
    monkeypatch.setattr(dispatcher, "nbu_public_rate", AsyncMock(return_value=None))
    task = await open_voice("public", instruction=PUBLIC_QUESTION)
    assert await dispatcher.dispatch_one()
    with pytest.raises(handoff.HandoffError):
        await receive_state(room=ROOM, task_id=task, actor="claude-duet")
    now[0] += timedelta(seconds=31)
    assert await dispatcher.dispatch_one()
    msgs = await messages_in(ROOM)
    assert [(m.message_id, m.to_agent) for m in msgs if m.message_id.startswith("dispatch-")] == [
        (f"dispatch-{task}", "dot"), (f"dispatch-{task}-claude-duet", "claude-duet")]
    assert await receive_state(room=ROOM, task_id=task, actor="dot") == "not_runnable"
    from vera_shared.room.messages import post_message

    await post_message(room=ROOM, task_id=task, message_id="late-primary-ack",
                       from_agent="dot", to_agent="vera", status="ack",
                       in_reply_to=f"dispatch-{task}", body="late")
    assert not await dispatcher.dispatch_one()
    assert await receive_state(room=ROOM, task_id=task, actor="claude-duet") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    result = await receive(task, "claude-duet")
    assert result["ok"] and result["task"]["lease_holder"] == "claude-duet"
    assert await receive(task, "claude-duet") == {"ok": False, "state": "already_taken"}
    assert await receive(task, "dot") == {"ok": False, "state": "not_runnable"}
    assert len([m for m in await messages_in(ROOM) if m.status == "ack" and m.from_agent == "claude-duet"]) == 1


@pytest.mark.parametrize(("guard", "instruction", "explicit"), [
    ("unknown", PUBLIC_QUESTION, False), ("own", "Прочитай мою историю", False),
    ("own", PUBLIC_QUESTION, True),
    ("own", "Посмотри в моей банковской выписке, какой курс доллара сегодня", False),
    ("own", "Какая сегодня погода и прочитай мою переписку", False),
    ("own", PUBLIC_QUESTION + " И прочитай мою почту", False),
])
async def test_only_trusted_public_voice_without_explicit_recipient_uses_fallback(
        sqlite_db, monkeypatch, guard, instruction, explicit):
    now = _voice_clock(monkeypatch)
    task = await open_voice("not-fallback", guard=guard, instruction=instruction, explicit=explicit)
    assert await dispatcher.dispatch_one()
    now[0] += timedelta(seconds=31)
    assert not await dispatcher.dispatch_one()
    assert [m.to_agent for m in await messages_in(ROOM) if m.message_id.startswith("dispatch-")] == ["dot"]
    with pytest.raises(handoff.HandoffError):
        await receive_state(room=ROOM, task_id=task, actor="claude-duet")


async def test_live_dot_handoff_is_not_recalled(sqlite_db, monkeypatch):
    now = _voice_clock(monkeypatch)
    task = await open_voice("dot-live", instruction=PUBLIC_QUESTION)
    assert await dispatcher.dispatch_one()
    assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    assert (await receive(task))["ok"]
    now[0] += timedelta(seconds=31)
    assert not await dispatcher.dispatch_one()
    assert not [m for m in await messages_in(ROOM) if m.to_agent == "claude-duet"]


async def test_verified_nbu_rate_is_delivered_by_normal_help_receipt_without_an_agent(sqlite_db, monkeypatch):
    now = _voice_clock(monkeypatch)
    monkeypatch.setenv("VOICE_RESULT_DELIVERY_SINCE", "2000-01-01T00:00:00Z")
    checked = datetime.now(UTC)
    day = checked.astimezone(KYIV).date()
    result = _parse([{"cc": "USD", "rate": 45.1234, "exchangedate": day.strftime("%d.%m.%Y")}], checked)
    assert result is not None
    official = AsyncMock(return_value=result)
    monkeypatch.setattr(dispatcher, "nbu_public_rate", official)
    task = await open_voice("nbu", instruction=PUBLIC_QUESTION)
    command_id = task.removeprefix("help-")
    async with get_session() as s:
        row = await s.get(VoiceCommandRow, command_id)
        row.status, row.help_state, row.task_opened_at = "opened", "opened", utc_naive_now()
    assert await dispatcher.dispatch_one()
    now[0] += timedelta(seconds=31)
    assert await dispatcher.dispatch_one()
    official.assert_awaited_once()
    assert await receive(task) == {"ok": False, "state": "already_completed"}
    assert not [m for m in await messages_in(ROOM) if m.status == "ack"]
    sender = Recorder()
    # The polling pass started just before the verified result was produced.
    pass_started = checked.replace(tzinfo=None) - timedelta(milliseconds=1)
    await help_worker.track_help(sender, pass_started)
    row = await queue_row(command_id)
    assert row.help_state == "closed" and row.source["delivery"]["message_id"] == 1
    assert len(sender.sent) == 1 and "45,1234" in sender.sent[0]
    assert "https://bank.gov.ua/en/markets/exchangerates" in sender.sent[0]
    await help_worker.track_help(sender, utc_naive_now())
    assert len(sender.sent) == 1


def test_nbu_parser_refuses_wrong_currency_date_and_nonfinite_rate():
    now = datetime(2026, 12, 24, 12, tzinfo=UTC)
    row = {"cc": "USD", "rate": 45.1234, "exchangedate": "24.12.2026"}
    assert _parse([row], now) is not None
    for changed in ({"cc": "EUR"}, {"exchangedate": "23.12.2026"}, {"rate": "NaN"}, {"rate": 0}):
        assert _parse([{**row, **changed}], now) is None
