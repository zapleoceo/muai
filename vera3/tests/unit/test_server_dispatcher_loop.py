"""The live loop survives lost bookkeeping, and a slow card delivery never holds the intake."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import jobs, rapid
from server_dispatcher import accounting, delivery_loop, live
from test_server_dispatcher_core import T0, Clock, FakeQueue, ok_result, ports
from vera_shared.inbox import live_dispatcher


@pytest.fixture
def loop(monkeypatch, tmp_path):
    """The loop over a list of tickets. Returns a runner and the pulses it wrote."""
    pulses = []
    monkeypatch.setattr(live_dispatcher, "read_control", AsyncMock(return_value={}))
    monkeypatch.setattr(live.studio, "find", AsyncMock(return_value={"enabled": True, "fast_dispatch": True}))
    monkeypatch.setattr(delivery_loop.server, "run_one", AsyncMock(return_value=False))

    async def run(tickets, enough):
        stop = asyncio.Event()

        async def put(kind, key, body):
            pulses.append(body)
            if enough(body):
                stop.set()

        monkeypatch.setattr(live.studio, "put", put)
        monkeypatch.setattr(live.jobs, "reserve", AsyncMock(
            side_effect=lambda _: tickets.pop(0) if tickets else None))
        async with asyncio.timeout(5):
            await live.run_live(ports(FakeQueue(ok_result()), Clock(T0)), stop, tmp_path / "pulse")
        return pulses

    return run


@pytest.mark.asyncio
async def test_lost_usage_record_keeps_the_decision(monkeypatch):
    save, retry = AsyncMock(side_effect=OSError("test-only details")), AsyncMock()
    monkeypatch.setattr(accounting, "save_receipt", save)
    monkeypatch.setattr(live.jobs, "retry", retry)

    async def process(ticket, *, agent, target_s):
        await agent({"id": 7}, 6)
        return rapid.DispatcherReceipt(7, None)

    decision = type("D", (), {"attempts": [], "usage": [{"job_id": 1}, {"job_id": 2}]})()
    monkeypatch.setattr(live, "decide_row", AsyncMock(return_value=({}, decision)))
    monkeypatch.setattr(live.rapid, "process_event", process)
    receipt, _, fault = await live._handle(ports(FakeQueue(ok_result()), Clock(T0)), {"id": "7", "fence": "f"})
    assert receipt.item_id == 7 and fault is None and save.await_count == 2
    retry.assert_not_awaited()  # решение уже записано, второй раз входящее не разбирается


@pytest.mark.asyncio
async def test_crashed_pass_is_reported_and_the_next_input_is_taken(loop, monkeypatch):
    async def handle(ports, ticket):
        if ticket["id"] == "1":
            raise RuntimeError("test-only details")
        return rapid.DispatcherReceipt(2, None), live.utc_naive_now(), None

    monkeypatch.setattr(live, "_handle", handle)
    monkeypatch.setattr(live, "PARALLEL", 1)
    pulses = await loop([{"id": "1"}, {"id": "2"}], lambda body: body["last_item_id"] == 2)
    assert "RuntimeError" in {body["error"] for body in pulses}


@pytest.mark.asyncio
async def test_stuck_deliveries_do_not_delay_new_inputs(loop, monkeypatch):
    running = 0

    async def deliver(kind, *, server_dispatcher):
        nonlocal running
        assert kind == jobs.DELIVERY and server_dispatcher
        running += 1
        await asyncio.Event().wait()

    async def handle(ports, ticket):
        await asyncio.sleep(0)
        # Passes end within one tick of the clock, and the pulse names the latest of them.
        return rapid.DispatcherReceipt(int(ticket["id"]), None), T0 + timedelta(seconds=int(ticket["id"])), None

    monkeypatch.setattr(delivery_loop.server, "run_one", deliver)
    monkeypatch.setattr(live, "_handle", handle)
    await loop([{"id": "1"}, {"id": "2"}, {"id": "3"}], lambda body: body["last_item_id"] == 3)
    assert running == delivery_loop.DELIVERY_PARALLEL == 1


@pytest.mark.asyncio
async def test_failed_delivery_pass_is_repeated(monkeypatch):
    done = asyncio.Event()
    outcomes = [OSError("test-only details"), True]

    async def deliver(*args, **kwargs):
        if not outcomes:
            done.set()
            return False
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(delivery_loop.server, "run_one", deliver)
    monkeypatch.setattr(delivery_loop, "IDLE_S", 0)
    allowed = asyncio.Event()
    allowed.set()
    tasks = delivery_loop.start_deliveries(allowed)
    async with asyncio.timeout(3):
        await done.wait()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
