"""A PM proposes effort, a recipient confirms it, the normal lease rules apply."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from dashboard.console import pm_handoff
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room import handoff, messages, task_progress, tasks

pytestmark = pytest.mark.asyncio
KEY = {"task_id": "pm-estimate", "room": "main"}
CARD = "/console/api/tasks/main/pm-estimate"
SEND = CARD + "/handoff"
BODY = {"to": "claude", "estimate_hours": "1,5", "expected_fencing_token": 1}


async def held(session="PM_Astra_Acer"):
    return await tasks.claim(**KEY, agent="dot", session=session, lease_seconds=600)


async def log():
    return await task_progress.history(**KEY, since_id=None, limit=50)


async def test_console_proposes_then_recipient_confirms(sqlite_db):
    original = await held()
    async with client(console_app()) as c:
        card = (await c.get(CARD)).json()
        assert card["estimate_hours"] is None and card["handoff"]["version"] == 1
        assert "dot" not in card["handoff"]["recipients"]
        assert (await c.post(SEND, json=BODY)).json() == {"ok": True}
        assert (await c.post(SEND, json=BODY)).status_code == 409
        pending = (await c.get(CARD)).json()
        assert pending["handoff"] is None and pending["estimate_hours"] is None
        assert pending["item"]["holder"]["agent"] == "dot"
        assert pending["item"]["holder"]["lease_until"] == original["lease_until"]
        event = pending["events"][-1]
        assert event["data"]["estimate_hours"] == 1.5 and event["data"]["initiated_by"] == "owner"
        inbox, _ = await messages.inbox(agent="claude", room="main", consumer="default",
                                        limit=10, since_id=None)
        forecast = "Оценка работы агента — 1,5 ч (прогноз)."
        assert forecast in inbox[-1]["body"]
        accepted = await handoff.accept(**KEY, agent="claude", offer_id=inbox[-1]["message_id"])
        assert accepted["estimate_hours"] == 1.5 and accepted["fencing_token"] == 2
        replies, _ = await messages.inbox(agent="dot", room="main", consumer="default",
                                          limit=10, since_id=None)
        assert forecast in replies[-1]["body"]
        current = (await c.get(CARD)).json()
        assert current["estimate_hours"] == 1.5 and current["item"]["holder"]["agent"] == "claude"
        assert current["item"]["priority"] == original["priority"]
        assert current["events"][-1]["data"]["previous_estimate_hours"] is None


async def test_recent_offer_on_long_running_task(sqlite_db):
    await held()
    async with sqlite_db() as db:
        db.add_all(RoomTaskEventRow(**KEY, kind="progress", text=str(i)) for i in range(205))
    offer = await handoff.offer(**KEY, agent="dot", fencing_token=1, to_agent="claude", estimate_hours=1.5)
    async with sqlite_db() as db:
        db.add_all(RoomTaskEventRow(**KEY, kind="heartbeat") for _ in range(205))
    async with client(console_app()) as c:
        story = (await c.get(CARD)).json()["events"]
        assert story[-1]["kind"] == "handoff_offer" and story[-1]["data"]["estimate_hours"] == 1.5
        await handoff.accept(**KEY, agent="claude", offer_id=offer["offer_id"])
        story = (await c.get(CARD)).json()["events"]
        assert [e["kind"] for e in story[-2:]] == ["handoff_offer", "handoff_accept"]
        assert story[-1]["data"]["estimate_hours"] == 1.5


async def test_no_forged_or_stale_manual_offer(sqlite_db):
    await held()
    app = console_app()
    async with client(app, signed_in=False) as c:
        assert (await c.post(SEND, json=BODY)).status_code == 401
    async with client(app) as c:
        assert (await c.post(SEND, json=BODY, headers={"Origin": "https://wrong.invalid"})).status_code == 403
        for value in (True, None, "nan", "0", -1, "1,2.3", " ", "9" * 400):
            assert (await c.post(SEND, json={**BODY, "estimate_hours": value})).status_code == 422
        assert (await c.post(SEND, json={**BODY, "to": "dot"})).status_code == 422
        assert (await c.post(SEND, json={**BODY, "expected_fencing_token": 2})).status_code == 409
        await held("Acer_Vera")
        assert (await c.get(CARD)).json()["handoff"] is None
        with pytest.raises(tasks.TaskBusy):
            await pm_handoff.send("main", KEY["task_id"], pm_handoff.OfferBody(**BODY), "dot")
        assert (await c.post(SEND, json=BODY)).status_code == 409
    assert not any(e["kind"].startswith("handoff") for e in await log())


@pytest.mark.parametrize("project", ["SIM", "Sniffer", "Veranda"])
async def test_any_project_can_receive_a_pm_offer(sqlite_db, project):
    await held()
    await tasks.update(**KEY, agent="dot", fencing_token=1, project=project)
    async with client(console_app()) as c:
        assert (await c.get(CARD)).json()["handoff"]["version"] == 1
        assert (await c.post(SEND, json=BODY)).json() == {"ok": True}


async def test_only_accepted_attempt_changes_estimate(sqlite_db):
    await held()
    first = await handoff.offer(**KEY, agent="dot", fencing_token=1, to_agent="claude",
                                estimate_hours="1.25")
    assert first["offered_estimate_hours"] == 1.25 and first["estimate_hours"] is None
    await handoff.accept(**KEY, agent="claude", offer_id=first["offer_id"])
    args = {**KEY, "agent": "claude", "fencing_token": 2, "to_agent": "dot"}
    old = await handoff.offer(**args, estimate_hours=7)
    declined = await handoff.decline(**KEY, agent="dot", offer_id=old["offer_id"])
    assert declined["estimate_hours"] == 1.25
    fresh = await handoff.offer(**args, estimate_hours=2.5)
    with pytest.raises(handoff.HandoffError):
        await handoff.accept(**KEY, agent="dot", offer_id=old["offer_id"])
    accepted = await handoff.accept(**KEY, agent="dot", offer_id=fresh["offer_id"])
    assert accepted["estimate_hours"] == 2.5
    carried = await handoff.offer(**KEY, agent="dot", fencing_token=3, to_agent="codex")
    assert carried["offered_estimate_hours"] == 2.5
    assert (await handoff.accept(**KEY, agent="codex"))["estimate_hours"] == 2.5
    changes = [e["data"] for e in await log() if "previous_estimate_hours" in (e["data"] or {})]
    assert [(d["previous_estimate_hours"], d["estimate_hours"]) for d in changes] == [
        (None, 1.25), (1.25, 2.5)]


async def test_message_failure_rolls_back_offer_and_accept(sqlite_db, monkeypatch):
    await held()

    async def fail(*args, **kwargs):
        raise RuntimeError("message failed")

    args = {**KEY, "agent": "dot", "fencing_token": 1, "to_agent": "claude", "estimate_hours": 4}
    before = await log()
    with monkeypatch.context() as m:
        m.setattr(handoff, "add_message", fail)
        with pytest.raises(RuntimeError):
            await handoff.offer(**args)
    assert await log() == before
    offer = await handoff.offer(**args)
    before = await log()
    monkeypatch.setattr(handoff, "add_message", fail)
    with pytest.raises(RuntimeError):
        await handoff.accept(**KEY, agent="claude", offer_id=offer["offer_id"])
    assert await log() == before
    cancelled = await handoff.cancel(**KEY, agent="dot", fencing_token=1, offer_id=offer["offer_id"])
    assert cancelled["estimate_hours"] is None
