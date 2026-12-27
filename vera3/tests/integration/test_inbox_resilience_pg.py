"""PostgreSQL: failures and doubts on the live path (inbox_items) end without the owner."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from dashboard.console.inbox import (
    delivery_recovery,
    failed,
    owner_question,
    stuck_signal,
)
from dashboard.console.studio_team import state as st
from server_dispatcher import live
from server_dispatcher.queue_client import QueueResult
from sqlalchemy import select
from test_inbox_live_path_pg import (  # noqa: F401
    ROOM,
    Context,
    Queue,
    _arrive,
    conn,
    rules,
)
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.inbox import doubts, jobs, limits
from vera_shared.inbox import receipt_store as store
from vera_shared.inbox import repo as items
from vera_shared.inbox.clarification import KIND, request_clarification
from vera_shared.inbox.dispatch_core.decide import Ports
from vera_shared.inbox.parity import mismatches
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.inbox.wake import TRIAGE, wake
from vera_shared.room import task_open
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


class Dead(Queue):
    async def ask(self, messages, deadline_s, idem_key):
        return QueueResult("timeout", 1, error_kind="timeout")


class Unsure(Queue):
    async def ask(self, messages, deadline_s, idem_key):
        self.calls.append(idem_key)
        return QueueResult("ok", 1, text=json.dumps({"reaction": "no_action", "confidence": 0.1}),
                           route={"queue": self.queue, "version": 1})


async def _pass(queue, second=None):
    ticket = await jobs.reserve(jobs.INPUT)
    assert ticket is not None
    await live._handle(Ports(Context(), queue, rules, second=second), ticket, process_event=rapid.process_event)


async def test_a_long_outage_ends_with_one_card_and_no_question(conn):  # noqa: F811
    key = str(await _arrive("Перенесите встречу на среду"))
    for number in range(limits.RECHECKS.tries + 1):
        await _pass(Dead())
        job = await st.find(jobs.INPUT, key)
        if job["state"] == "failed":
            break
        assert job["due"] and job["rechecks"] == number + 1
        await st.put(jobs.INPUT, key, {**job, "due": jobs.stamp(utc_naive_now())})
    assert job["state"] == "failed" and not job.get("due") and not await jobs.reserve(jobs.INPUT)
    assert (await items.get("event", key)).job_state == "failed" and await mismatches() == (0, [])
    assert not await st.find(KIND, key)
    [found] = await failed.find_failed(utc_naive_now(), stuck_signal.SCAN)
    assert found["id"] == key
    card = await stuck_signal.check()
    assert f"№{key}" in await conn.fetchval("SELECT next_action FROM room_tasks WHERE task_id=$1", card)
    await st.put(*stuck_signal.KEY, {**await st.find(*stuck_signal.KEY), "checked": "2020-01-01T00:00:00",
                                     "opened": "2020-01-01T00:00:00"})
    assert await stuck_signal.check() is None


async def _triaged(conn, key, status="done", importance=10, chat="channel", **triage):  # noqa: F811
    await conn.execute("UPDATE events SET triage_status=$2, importance=$3, triage_metadata=$4::jsonb, "
                       "metadata=$5::jsonb WHERE id=$1",
                       int(key), status, importance, json.dumps(triage), json.dumps({"chat_kind": chat}))


@pytest.mark.parametrize("status", ["pending", "processing"])
async def test_a_quiet_doubt_waits_for_the_triage_and_then_sees_what_matters(conn, status):  # noqa: F811
    key = str(await _arrive("ок"))
    await _triaged(conn, key, status)
    await _pass(Unsure(), Unsure())
    receipt = await st.find(store.RECEIPT, key)
    assert (receipt["decision"], receipt["reaction"]) == ("pending", TRIAGE)
    await _triaged(conn, key, importance=90, needs_action=True)
    assert await wake(int(key), TRIAGE)
    await _pass(Unsure(), Unsure())
    receipt = await st.find(store.RECEIPT, key)
    assert (receipt["decision"], receipt["handover"]) == ("action", "owner")
    assert await mismatches() == (0, [])


async def test_a_triage_that_never_ends_gives_a_card_after_two_calls(conn):  # noqa: F811
    key, first, second = str(await _arrive("ок")), Unsure(), Unsure()
    await _triaged(conn, key, "pending")
    for waits in range(1, doubts.TRIAGE_WAITS + 1):
        await _pass(first, second)
        job = await st.find(jobs.INPUT, key)
        assert (job["state"], job["triage_waits"], len(first.calls)) == ("fallback", waits, 1)
        assert await mismatches() == (0, [])
        await st.put(jobs.INPUT, key, {**job, "due": jobs.stamp(utc_naive_now())})
    await _pass(first, second)
    receipt = await st.find(store.RECEIPT, key)
    assert (receipt["decision"], receipt["handover"]) == ("action", "owner")
    assert len(first.calls) == len(second.calls) == 2 and not await st.find(KIND, key)


@pytest.mark.parametrize("status", ["done", "pending"])
async def test_a_doubt_about_a_person_is_a_card_at_once(conn, status):  # noqa: F811
    key = str(await _arrive("Жду от тебя ответ по аренде"))
    await _triaged(conn, key, status, chat="private", needs_action=False)
    await _pass(Unsure(), Unsure())
    receipt = await st.find(store.RECEIPT, key)
    assert (receipt["decision"], receipt["handover"]) == ("action", "owner") and not await st.find(KIND, key)


async def test_an_unsure_verdict_is_kept_with_a_mark(conn):  # noqa: F811
    key = str(await _arrive("ок"))
    await _triaged(conn, key, needs_action=False)
    await _pass(Unsure(), Unsure())
    receipt = await st.find(store.RECEIPT, key)
    assert (receipt["decision"], receipt["low_confidence"]) == ("memory", True)
    assert (await items.get("event", key)).decision == "memory" and await mismatches() == (0, [])
    assert not await st.find(KIND, key)


async def test_an_unasked_question_is_found_by_its_number(conn):  # noqa: F811
    ident = await _arrive("Что с этим делать")
    async with get_session() as db:
        assert await request_clarification(db, ident, "Как поступить с этим сообщением?", project="itstep",
                                           required=True, signal_group="g")
    [found] = await owner_question.find_unasked(utc_naive_now(), timedelta(days=2))
    assert found["id"] == str(ident)


async def test_a_new_card_of_a_protected_project_is_offered_again(conn):  # noqa: F811
    assert (await st.find("inbox", "recovery"))["since"]
    async with get_session() as db:
        await task_open.open_in_session(db, room=ROOM, task_id="sim-card", agent="office_dashboard",
                                        title="Проверка", project="SIM", priority=1, auto_pickup=True,
                                        responsible="Server_Dispatcher", next_action="Проверить")
    [ticket] = await st.rows(jobs.DELIVERY)
    await st.put(jobs.DELIVERY, ticket["id"], {**{k: v for k, v in ticket.items() if k != "due"},
                                               "state": "protected"})
    await delivery_recovery.recover_deliveries()
    again = await st.find(jobs.DELIVERY, ticket["id"])
    async with get_session() as db:
        assert (await db.scalar(select(RoomTaskRow).where(RoomTaskRow.task_id == "sim-card"))).project == "SIM"
    assert again["state"] == "queued" and again["due"]
