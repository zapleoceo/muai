"""Media is decided on its recognised text, the flow report names stuck numbers, DOT and Duet get one card."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import flow, handover, jobs, media_wait, rapid, repo, stuck_signal
from dashboard.console.studio_team import state as st
from test_inbox_dispatch import add, event
from test_inbox_recovery import configure, lease
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.intake_common import office_room
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
HEAD = "Author: @friend [counterparty]\nFrom: Friend\nChat: Friend (user)\nDirection: received\n---\n"
PHOTO = {"media_kind": "photo", "chat_kind": "private"}


@pytest.fixture
def one(monkeypatch):
    monkeypatch.setenv("INBOX_TRIAGE", "one")
    monkeypatch.setenv("INBOX_STORE", "kv")


async def setup_inbox(hours=48):
    await configure()
    cfg = await st.find("inbox", "config")
    since = jobs.stamp(utc_naive_now() - timedelta(hours=hours))
    await st.put("inbox", "config", {**cfg, "unified_since": since})
    await st.put("inbox", "recovery", {"since": since})


def photo(ident, **kw):
    row = event(ident, status="media_pending", meta=PHOTO, **kw)
    row.content_text = HEAD + "[photo]"
    return row


async def recognise(ident, text):
    async with get_session() as db:
        row = await db.get(EventRow, ident)
        row.triage_status = "pending"
        row.content_text = HEAD + "[photo]\n--- recognized photo ---\n" + text


async def test_photo_waits_for_recognition_then_is_decided_on_text(sqlite_db, one):
    await setup_inbox()
    await add(sqlite_db, photo(1, received_at=utc_naive_now() - timedelta(seconds=5)))
    agent = AsyncMock(return_value={"route": "memory"})
    await rapid.process_event(await lease(1), agent=agent)
    agent.assert_not_awaited()
    first = await st.find(repo.RECEIPT, "1")
    assert (first["decision"], first["reaction"]) == ("pending", "media")
    assert first["first_ms"] == first["decision_ms"] and not first["late"]
    ticket = await st.find(jobs.INPUT, "1")
    assert ticket["state"] == "specialist" and ticket["due"] > jobs.stamp(utc_naive_now())

    assert await media_wait.wake_recognized() == 0
    await recognise(1, "Счёт за аренду, оплатить до пятницы")
    assert await media_wait.wake_recognized() == 1
    ticket = await st.find(jobs.INPUT, "1")
    assert ticket["due"] <= jobs.stamp(utc_naive_now())
    assert await media_wait.wake_recognized() == 0

    await rapid.process_event(await lease(1, **ticket), agent=agent)
    agent.assert_awaited_once()
    assert "оплатить до пятницы" in agent.await_args.args[0]["content"]
    final = await st.find(repo.RECEIPT, "1")
    assert final["decision"] == "memory" and final["first_ms"] == first["first_ms"]


@pytest.mark.parametrize("body,waits", [
    ("[photo]", True), ("[voice: 12s]", True), ("[audio: 3s]  ", True),
    ("[photo] Оплати счёт до пятницы", False), ("Купи хлеб", False)])
async def test_only_a_bare_placeholder_waits(body, waits):
    assert media_wait.awaiting({"status": "media_pending", "content": HEAD + body}) is waits
    assert not media_wait.awaiting({"status": "pending", "content": HEAD + body})


async def test_wake_leaves_other_pending_inputs_alone(sqlite_db, one):
    await setup_inbox()
    await add(sqlite_db, event(1, status="pending"), photo(2))
    later = jobs.stamp(utc_naive_now() + timedelta(minutes=5))
    for ident, reaction in (("1", "payment_notice"), ("2", "media")):
        await st.put(repo.RECEIPT, ident, {"decision": "pending", "reaction": reaction})
        await st.put(jobs.INPUT, ident, {"state": "specialist", "due": later})
    assert await media_wait.wake_recognized() == 0
    assert (await st.find(jobs.INPUT, "1"))["due"] == later


async def test_flow_report_has_stages_sla_and_stuck_numbers_only(sqlite_db, one):
    await setup_inbox()
    now = utc_naive_now()
    await add(sqlite_db,
              event(1, received_at=now - timedelta(minutes=20)),
              event(2, received_at=now - timedelta(minutes=10)),
              photo(3, received_at=now - timedelta(hours=2)),
              event(4, received_at=now - timedelta(minutes=10)),
              event(5, received_at=now),
              event(6, received_at=now - timedelta(minutes=30)))
    await st.put(repo.RECEIPT, "1", {"decision": "memory", "decision_ms": 4000, "first_ms": 4000})
    await st.put(repo.RECEIPT, "3", {"decision": "pending", "reaction": "media", "decision_ms": 2000})
    await st.put(jobs.INPUT, "3", {"state": "specialist", "due": jobs.stamp(now + timedelta(minutes=9))})
    await st.put(repo.RECEIPT, "4", {"decision": "pending", "reaction": "verify_after_triage",
                                     "decision_ms": 50_000})
    await st.put(jobs.INPUT, "4", {"state": "fallback"})
    await st.put(repo.RECEIPT, "6", {"decision": "pending", "decision_ms": 9000})
    await st.put(jobs.INPUT, "6", {"state": "fallback", "manual_review": True,
                                   "due": jobs.stamp(now + timedelta(minutes=30))})
    data = await flow.report()
    assert data["stages"] == {"decided": 1, "no_job": 2, "media": 1, "rechecking": 1, "slow_lane": 1}
    stuck = {item["id"]: item["stage"] for item in data["stuck"]["items"]}
    assert stuck == {2: "no_job", 3: "media_stalled", 4: "no_attempt", 6: "slow_lane"}
    sla = data["sla"]
    # 1, 3 and 6 reacted in time, 4 late, 2 is still open after 30 s. 5 is inside its budget.
    assert (sla["measured"], sla["on_time"], sla["late"]) == (5, 3, 2)
    assert "private" not in str(data)


async def test_stuck_numbers_reach_dot_and_duet_once(sqlite_db, one):
    await setup_inbox()
    now = utc_naive_now()
    items = [{"id": 7, "stage": "no_job", "age_s": 90}, {"id": 8, "stage": "slow_lane", "age_s": 900}]
    key = await stuck_signal.signal(items, now)
    assert key and key.startswith("vera-inflow-stuck-")
    async with get_session() as db:
        card = await db.get(RoomTaskRow, (office_room(), key))
    assert card.responsible == SERVER_DISPATCHER and card.project == handover.PRIVATE and card.auto_pickup
    assert "№7" in card.next_action and "№8" in card.next_action and not card.refs
    assert await stuck_signal.signal(items, now) is None
    more = [*items, {"id": 9, "stage": "no_attempt", "age_s": 400}]
    assert await stuck_signal.signal(more, now + timedelta(minutes=1)) is None
    again = await stuck_signal.signal(more, now + stuck_signal.GAP + timedelta(seconds=1))
    async with get_session() as db:
        card = await db.get(RoomTaskRow, (office_room(), again))
    assert "№9" in card.next_action and "№7" not in card.next_action


async def test_check_is_throttled(sqlite_db, one, monkeypatch):
    await setup_inbox()
    report = AsyncMock(return_value={"stuck": {"items": []}})
    monkeypatch.setattr(flow, "report", report)
    assert await stuck_signal.check() is None
    assert await stuck_signal.check() is None
    report.assert_awaited_once()
