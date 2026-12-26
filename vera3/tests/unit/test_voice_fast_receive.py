"""A genuine receiver must still get a real, exclusive Vera offer before work."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from bot_telegram import (
    dispatch_delivery,
    dispatch_handoff,
    dispatch_state,
    dispatcher,
    help_worker,
)
from vera_mcp import duet_wake
from vera_mcp.room_handoff_tools import room_task_handoff_accept
from vera_shared import duet_wake as target
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.room import handoff, tasks
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help import fast_receive, nbu_rate
from vera_shared.voice_help.fact_route import fresh_result
from vera_shared.voice_help.fast_receive import receive_state
from vera_shared.voice_help.nbu_rate import KYIV, _parse
from vera_shared.voice_help.status_read import voice_status_for_task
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
    for module in (dispatcher, dispatch_delivery, dispatch_handoff):
        monkeypatch.setattr(module, "utc_naive_now", lambda: now[0])
    monkeypatch.setattr(dispatch_state.random, "uniform", lambda a, b: 1.0)
    return now


async def test_public_voice_without_dot_ack_switches_to_duet_and_accepts_once(sqlite_db, monkeypatch):
    now = _voice_clock(monkeypatch)
    monkeypatch.setattr(dispatch_handoff, "nbu_public_rate", AsyncMock(return_value=None))
    task = await open_voice("public", instruction=PUBLIC_QUESTION)
    assert await dispatcher.dispatch_one()
    with pytest.raises(handoff.HandoffError):
        await receive_state(room=ROOM, task_id=task, actor="claude-duet")
    now[0] += timedelta(seconds=31)
    assert await dispatcher.dispatch_one()
    msgs = await messages_in(ROOM)
    assert [(m.message_id, m.to_agent) for m in msgs if m.message_id.startswith("dispatch-")] == [
        (f"dispatch-{task}", "dot"), (f"dispatch-{task}-claude-duet", "claude-duet")]
    assert not await dispatcher.dispatch_one()
    assert await receive_state(room=ROOM, task_id=task, actor="claude-duet") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    result = await receive(task, "claude-duet")
    assert result["ok"] and result["task"]["lease_holder"] == "claude-duet"
    assert await receive(task, "claude-duet") == {"ok": False, "state": "already_taken"}
    with pytest.raises(handoff.HandoffError):
        await receive(task, "dot")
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
    checked = datetime.now(UTC)
    day = checked.astimezone(KYIV).date()
    result = _parse([{"cc": "USD", "rate": 45.1234, "exchangedate": day.strftime("%d.%m.%Y")}], checked)
    assert result is not None
    official = AsyncMock(return_value=result)
    monkeypatch.setattr(dispatch_handoff, "nbu_public_rate", official)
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


async def _switched(suffix, monkeypatch):
    now = _voice_clock(monkeypatch)
    monkeypatch.setattr(dispatch_handoff, "nbu_public_rate", AsyncMock(return_value=None))
    task = await open_voice(suffix, instruction=PUBLIC_QUESTION)
    assert await dispatcher.dispatch_one()
    now[0] += timedelta(seconds=31)
    assert await dispatcher.dispatch_one()
    return now, task


async def _card(task):
    async with get_session() as s:
        return await s.get(RoomTaskRow, (ROOM, task))


async def test_silent_card_waits_for_the_ordinary_rounds_of_both(sqlite_db, monkeypatch):
    now, task = await _switched("silent", monkeypatch)
    [asked] = [m for m in await messages_in(ROOM) if m.to_agent == "claude-duet"]
    assert "receive_voice_dispatch=true" in asked.body
    for _ in range(6):  # more than an hour after the switch
        now[0] += timedelta(minutes=11)
        assert not await dispatcher.dispatch_one()
    assert (await _card(task)).status == "in_progress"
    now[0] += timedelta(minutes=5)
    assert await dispatcher.dispatch_one()
    card = await _card(task)
    assert card.status == "blocked" and card.lease_holder is None
    assert len([m for m in await messages_in(ROOM) if m.to_agent == "claude-duet"]) == 1


@pytest.mark.parametrize("duet_answered", [False, True])
async def test_late_dot_takes_the_card_that_duet_has_not_accepted(sqlite_db, monkeypatch, duet_answered):
    now, task = await _switched("late-dot", monkeypatch)
    if duet_answered:
        assert await receive_state(room=ROOM, task_id=task, actor="claude-duet") == "waiting_for_offer"
        assert await dispatcher.dispatch_one()
        assert (await _card(task)).pending_handoff_to == "claude-duet"
    now[0] += timedelta(minutes=10)
    assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    assert (await _card(task)).pending_handoff_to == "dot"
    assert not await dispatcher.dispatch_one()
    result = await receive(task)
    assert result["ok"] and result["task"]["lease_holder"] == "dot"
    with pytest.raises(handoff.HandoffError):
        await receive(task, "claude-duet")


async def test_unused_receipt_of_dot_does_not_hold_duet_back(sqlite_db, monkeypatch):
    now = _voice_clock(monkeypatch)
    monkeypatch.setattr(dispatch_handoff, "nbu_public_rate", AsyncMock(return_value=None))
    task = await open_voice("lapsed", instruction=PUBLIC_QUESTION)
    assert await dispatcher.dispatch_one()
    assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    now[0] += timedelta(seconds=31)
    assert await dispatcher.dispatch_one()  # DOT has not accepted: Duet is asked too
    assert (await _card(task)).pending_handoff_to is None
    assert not await dispatcher.dispatch_one()
    # DOT comes back later: a new receipt, a new offer.
    monkeypatch.setattr(fast_receive, "utc_naive_now", lambda: utc_naive_now() + timedelta(seconds=40))
    assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_offer"
    monkeypatch.setattr(fast_receive, "utc_naive_now", utc_naive_now)
    assert await dispatcher.dispatch_one()
    assert (await receive(task))["ok"]


async def test_receipt_near_the_end_still_gives_time_to_accept(sqlite_db, monkeypatch):
    now, task = await _switched("near-end", monkeypatch)
    now[0] += timedelta(seconds=dispatch_state.FALLBACK_WAIT_S - 5)
    assert await receive_state(room=ROOM, task_id=task, actor="claude-duet") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    now[0] += timedelta(seconds=dispatch_state.RECEIPT_WAIT_S - 1)
    assert not await dispatcher.dispatch_one()
    now[0] += timedelta(seconds=2)
    assert await dispatcher.dispatch_one()
    assert (await _card(task)).status == "blocked"


async def test_status_and_timings_see_the_receipt_of_duet(sqlite_db, monkeypatch):
    _, task = await _switched("status", monkeypatch)
    before = await voice_status_for_task(ROOM, task)
    assert not before["dispatch_ack"] and before["timings"]["ack_s"] is None
    assert await receive_state(room=ROOM, task_id=task, actor="claude-duet") == "waiting_for_offer"
    after = await voice_status_for_task(ROOM, task)
    assert after["dispatch_ack"] and after["timings"]["ack_s"] is not None


async def test_duet_is_woken_once_for_one_request(sqlite_db, monkeypatch):
    fire = AsyncMock(return_value=200)
    setting = target.WakeSetting(target.WakeTarget("claude-duet", "trig_01ABC", "synthetic"), "server")
    monkeypatch.setattr(target, "fire", fire)
    monkeypatch.setattr(target, "current_setting", AsyncMock(return_value=setting))
    now = _voice_clock(monkeypatch)
    monkeypatch.setattr(dispatch_handoff, "nbu_public_rate", AsyncMock(return_value=None))
    task = await open_voice("wake", instruction=PUBLIC_QUESTION)
    assert await dispatcher.dispatch_one()
    await duet_wake.wake_for_voice()
    assert not duet_wake._pending  # only DOT is asked
    now[0] += timedelta(seconds=31)
    assert await dispatcher.dispatch_one()
    for _ in range(3):
        await duet_wake.wake_for_voice()
        await asyncio.gather(*duet_wake._pending)
        now[0] += timedelta(minutes=10)
        await dispatcher.dispatch_one()
    [call] = fire.await_args_list
    [asked] = [m for m in await messages_in(ROOM) if m.to_agent == "claude-duet"]
    assert str(asked.id) in call.args[1] and PUBLIC_QUESTION not in call.args[1] and task not in call.args[1]


async def test_no_wake_when_the_card_is_already_taken(sqlite_db, monkeypatch):
    fire = AsyncMock(return_value=200)
    monkeypatch.setattr(target, "fire", fire)
    _, task = await _switched("taken", monkeypatch)
    assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    assert (await receive(task))["ok"]
    await duet_wake.wake_for_voice()
    assert not duet_wake._pending and not fire.await_count


@pytest.mark.parametrize("wake", ["off", "paused", "broken"])
async def test_card_does_not_depend_on_the_wake(sqlite_db, monkeypatch, wake):
    """No setting, a paused routine (HTTP 400) or a network error: one call at most, Duet comes on her round."""
    setting = target.WakeSetting(target.WakeTarget("claude-duet", "trig_01ABC", "synthetic"), "server")
    fire = AsyncMock(return_value=400, side_effect=httpx.ConnectError("down") if wake == "broken" else None)
    monkeypatch.setattr(target, "fire", fire)
    monkeypatch.setattr(target, "current_setting", AsyncMock(return_value=None if wake == "off" else setting))
    now, task = await _switched(f"wake-{wake}", monkeypatch)
    for _ in range(3):
        await duet_wake.wake_for_voice()
        await asyncio.gather(*duet_wake._pending)
    assert fire.await_count == (0 if wake == "off" else 1)
    now[0] += timedelta(minutes=59)
    assert not await dispatcher.dispatch_one()
    assert await receive_state(room=ROOM, task_id=task, actor="claude-duet") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    assert (await receive(task, "claude-duet"))["ok"]


async def test_wake_mark_is_not_a_receipt(sqlite_db, monkeypatch):
    setting = target.WakeSetting(target.WakeTarget("claude-duet", "trig_01ABC", "synthetic"), "server")
    monkeypatch.setattr(target, "fire", AsyncMock(return_value=200))
    monkeypatch.setattr(target, "current_setting", AsyncMock(return_value=setting))
    _, task = await _switched("mark", monkeypatch)
    await duet_wake.wake_for_voice()
    await asyncio.gather(*duet_wake._pending)
    status = await voice_status_for_task(ROOM, task)
    assert status["dispatch_ack"] is False and status["timings"]["ack_s"] is None
    assert status["accepted_executor"] is None and status["handoff_offered_to"] is None


async def test_repeated_calls_leave_one_receipt_and_one_offer(sqlite_db, monkeypatch):
    _, task = await _switched("repeat", monkeypatch)
    for _ in range(3):
        assert await receive_state(room=ROOM, task_id=task, actor="claude-duet") == "waiting_for_offer"
    assert await dispatcher.dispatch_one()
    for _ in range(3):
        assert await receive_state(room=ROOM, task_id=task, actor="claude-duet") == "offered"
        assert not await dispatcher.dispatch_one()
    room = await messages_in(ROOM)
    assert len([m for m in room if m.status == "ack"]) == 1
    assert len([m for m in room if m.message_id.startswith("handoff-")]) == 1


async def test_ack_after_the_end_does_not_revive_the_card(sqlite_db, monkeypatch):
    now, task = await _switched("after-end", monkeypatch)
    now[0] += timedelta(seconds=dispatch_state.FALLBACK_WAIT_S + 1)
    assert await dispatcher.dispatch_one()
    for actor in ("dot", "claude-duet"):
        assert await receive_state(room=ROOM, task_id=task, actor=actor) == "not_runnable"
    assert not await dispatcher.dispatch_one()
    assert (await _card(task)).status == "blocked"


@pytest.mark.parametrize(("checked", "day"), [
    (datetime(2026, 12, 24, 23, 59, 50, tzinfo=KYIV), "24.12.2026"),
    (datetime(2026, 10, 25, 23, 30, tzinfo=KYIV), "25.10.2026"),  # the last hour of a 25-hour day
])
async def test_rate_received_before_midnight_still_reaches_the_owner(checked, day):
    checked = checked.astimezone(UTC)
    note, _ = _parse([{"cc": "USD", "rate": 45.1234, "exchangedate": day}], checked)
    shown = fresh_result(note, checked + timedelta(seconds=20))
    assert shown is not None and f"на {day}: 45,1234" in shown
    assert fresh_result(note, checked + timedelta(minutes=31)) is None


async def test_receipt_during_the_rate_request_gets_an_offer(sqlite_db, monkeypatch):
    now = _voice_clock(monkeypatch)
    task = await open_voice("ack-during-nbu", instruction=PUBLIC_QUESTION)

    async def first_receipt_then_failure(*_args, **_kwargs):
        assert not [m for m in await messages_in(ROOM) if m.status == "ack"]
        assert await receive_state(room=ROOM, task_id=task, actor="dot") == "waiting_for_offer"
        raise httpx.ConnectError("down")

    monkeypatch.setattr(nbu_rate.httpx.AsyncClient, "get", first_receipt_then_failure)
    assert await dispatcher.dispatch_one()
    now[0] += timedelta(seconds=31)
    assert await dispatcher.dispatch_one()
    assert await dispatcher.dispatch_one()
    assert (await _card(task)).pending_handoff_to == "dot"
    result = await receive(task)
    assert result["ok"] and result["task"]["lease_holder"] == "dot"
    assert await receive(task) == {"ok": False, "state": "already_taken"}
    with pytest.raises(handoff.HandoffError):
        await receive(task, "claude-duet")
    assert not await dispatcher.dispatch_one()
    assert (await _card(task)).lease_holder == "dot"
    room = await messages_in(ROOM)
    assert len([m for m in room if m.message_id.startswith("handoff-")]) == 1
    assert len([m for m in room if m.status == "ack"]) == 1
