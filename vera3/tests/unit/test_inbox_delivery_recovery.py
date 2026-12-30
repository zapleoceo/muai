"""Returned tasks must have one current delivery, without bypassing an owner or QA hold."""
from datetime import timedelta

import pytest
from dashboard.console import repo, stuck_view
from dashboard.console.inbox import delivery_recovery, delivery_retry, feed
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from sqlalchemy import select
from test_inbox_dispatch import add
from test_inbox_recovery import configure
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import (
    delivery,
    delivery_issue,
    delivery_safety,
    pickup_backoff,
    selection,
)
from vera_shared.inbox.wake import FAILED
from vera_shared.office.dispatcher_names import (
    DISPATCHER,
    LEGACY_DISPATCHER,
    SERVER_DISPATCHER,
)
from vera_shared.office.task_intake import ASSIGNED, MANUAL
from vera_shared.room import owner_task_actions, task_queue, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.owner_block import snooze_until
from vera_shared.room.task_attention import attention_map
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def task(key, **kw):
    return RoomTaskRow(room="main", task_id=key, title="Проверка", created_by="dot", project="Office",
                       responsible="Acer_Inbox", auto_pickup=True, **kw)


def event(key, kind, **kw):
    return RoomTaskEventRow(room="main", task_id=key, kind=kind, **kw)


@pytest.mark.parametrize("waiting", [False, True])
async def test_continue_lifts_snooze_on_already_open_card(sqlite_db, waiting):
    await configure()
    now = utc_naive_now()
    wait = {"waiting_decision_owner": "owner", "waiting_until": now + timedelta(hours=1),
                "waiting_reason": "decision"} if waiting else {}
    await add(sqlite_db, task("free", **wait), event("free", "created"))
    kwargs = {"room": "main", "task_id": "free", "reason": "continue"}
    await owner_task_actions.snooze_by_owner(**kwargs)
    result = await owner_task_actions.continue_by_owner(**kwargs)
    assert result["changed"] and result["waiting_decision_owner"] is None and result["waiting_until"] is None
    assert not (await owner_task_actions.continue_by_owner(**kwargs))["changed"]
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "free"))
        assert await snooze_until(db, "main", "free") is None
        assert not (await attention_map(db, [row], now))["main", "free"].owner_paused
        assert await delivery_safety._safe(db, row)
    await owner_task_actions.snooze_by_owner(**kwargs)
    async with sqlite_db() as db:
        assert await snooze_until(db, "main", "free") > now


@pytest.mark.parametrize("scenario", ["owner", "agent", "later_wait", "later_snooze"])
async def test_replay_owner_continue_once_without_overriding_later_decisions(sqlite_db, scenario):
    await configure()
    now = utc_naive_now()
    wait = {"decision_owner": "owner"}
    snooze = {"action": "owner_snooze", "until": (now + timedelta(days=2)).isoformat()}
    rows = [task("old", waiting_decision_owner="owner", waiting_reason="old decision",
                 waiting_until=now - timedelta(hours=2)),
            event("old", "created", id=81), event("old", "waiting", id=82, data=wait),
            event("old", "watchdog_action", id=83, data=snooze),
            event("old", "unblocked", id=84, agent="owner", at=now,
                  source_kind="agent" if scenario == "agent" else "human",
                  data={"by": "owner", "prior_status": "in_progress", "auto_pickup": True}),
            event("old", "metadata_updated", id=85)]
    if scenario == "later_wait":
        rows.append(event("old", "waiting", id=86, data=wait))
    if scenario == "later_snooze":
        rows.append(event("old", "watchdog_action", id=86, data=snooze))
    await add(sqlite_db, *rows)
    for _ in range(2):
        await delivery_recovery.recover_deliveries()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "old"))
        assert bool(row.waiting_decision_owner) == (scenario in {"agent", "later_wait"})
        assert bool(await snooze_until(db, "main", "old")) == (scenario in {"agent", "later_snooze"})
        assert bool(await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "81"))) == (scenario == "owner")
        proofs = list(await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "wait_resolved")))
        assert len(proofs) == int(scenario in {"owner", "later_snooze"})


@pytest.mark.parametrize("state", [None, "protected", "accepted", "reassigned"])
async def test_reopens_only_one_delivery_and_escalates_to_dispatcher(sqlite_db, state):
    await configure()
    now = utc_naive_now()
    await add(sqlite_db, task("free"), event("free", "created", id=92), event("free", "claimed", agent="dot"))
    if state:
        await st.put(jobs.DELIVERY, "92", {"id": "92", "room": "main", "task": "free",
                                          "state": state, "attempt": 3, "sent_at": "old", "escalated_at": "old"})
    await delivery_recovery.recover_deliveries()
    ticket = await st.find(jobs.DELIVERY, "92")
    assert ticket["state"] == "queued" and ticket["due"] and "sent_at" not in ticket
    assert ticket["attempt"] == (6 if state else 3)
    await delivery_recovery.recover_deliveries()
    assert ticket == await st.find(jobs.DELIVERY, "92")
    async with sqlite_db() as db:
        item = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "92"))
        row = await db.get(RoomTaskRow, ("main", "free"))
        await delivery._advance(db, item, row, now)
        assert item.body["state"] == "sent"
        await delivery._advance(db, item, row, now + delivery_issue.ACK)
        await delivery._advance(db, item, row, now + 2 * delivery_issue.ACK)
        messages = (await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id))).all()
        assert len(messages) == 2 and messages[-1].body.startswith(DISPATCHER)
        assert row.responsible == "Acer_Inbox" and not row.lease_holder
        row.status = "done"
        await delivery._advance(db, item, row, now + 3 * delivery_issue.ACK)
        assert item.body["state"] == "done" and "due" not in item.body


async def test_recovery_protects_holds_and_rechecks_after_resume(sqlite_db):
    await configure()
    now = utc_naive_now()
    rows = [task("qa"), task("owner"), task("snooze"), task("hold", pending_handoff_to="other"),
            task("wait", waiting_until=now + timedelta(minutes=5)), task("deps", depends_on=["missing"]),
            task("blocked", status="blocked"), task("final", status="done"), task("manual"), task("queued")]
    rows[-2].auto_pickup = False
    await add(sqlite_db, *rows, *(event(row.task_id, "created", id=i) for i, row in enumerate(rows, 1)),
              event("qa", "review"), event("owner", "paused", agent="owner", data={"by": "owner"}),
              event("snooze", "watchdog_action", data={"action": "owner_snooze",
                    "until": (now + timedelta(minutes=3)).isoformat()}))
    existing = {"id": "10", "state": "queued", "fence": "other", "due": jobs.stamp(now)}
    await st.put(jobs.DELIVERY, "10", existing)
    await delivery_recovery.recover_deliveries()
    assert await st.find(jobs.DELIVERY, "10") == existing
    assert (await st.find(jobs.DELIVERY, "4"))["state"] == "queued"
    for i in (1, 2, 3, 5, 6, 7, 8, 9):
        assert not await st.find(jobs.DELIVERY, str(i)), i
    await add(sqlite_db, event("owner", "resumed", agent="owner", data={"by": "owner"}))
    await delivery_recovery.recover_deliveries()
    assert (await st.find(jobs.DELIVERY, "2"))["state"] == "queued"


async def test_current_queue_and_first_acceptance_are_distinct(sqlite_db):
    now = utc_naive_now()
    past = now - timedelta(days=2)
    await add(sqlite_db, task("back"), event("back", "handoff_accept", agent="dot"),
              task("scheduled", waiting_until=now + timedelta(hours=1)),
              task("fresh"), event("fresh", "claimed", agent="vera"),
              task("owner", status="in_progress", lease_holder="dot", lease_until=past,
                   last_progress_at=past, waiting_until=past, waiting_decision_owner="owner",
                   waiting_reason="Нужно ваше решение"))
    data = await feed.inbox("", "unclaimed", "", "")
    assert data["counts"]["unclaimed"] == 2 and data["counts"]["waiting"] == 2 and not data["counts"]["stuck"]
    assert {m["task"]["task_id"]: bool(m["task"].get("returned")) for m in data["items"]} == {
        "fresh": False, "back": True}
    waiting = (await feed.inbox("", "waiting", "", ""))["items"]
    owner = next(m["task"] for m in waiting if m["task"]["task_id"] == "owner")
    assert owner["owner_signal"] == "question" and not owner["wait_elapsed"] and not owner["checkpoint"]
    assert (await stuck_view.stuck_view()).areas["all"].count == 0
    async with sqlite_db() as db:
        pairs = await repo.created_and_first_claim(db, past)
    assert sum(first is not None for _, first in pairs) == 1


async def test_paused_dispatcher_and_excluded_history_never_replay(sqlite_db, monkeypatch):
    await configure()
    cfg = await st.find("inbox", "config")
    await st.put("inbox", "config", {**cfg, "fast_paused": True})
    protected = task("excluded")
    protected.project = "SIM"
    await add(sqlite_db, protected, event("excluded", "created", id=1), task("free"),
              event("free", "created", id=2))
    monkeypatch.setattr(delivery_recovery, "PAGE", 1)
    assert await delivery_recovery.recover_deliveries("excluded") == "free"
    assert not await st.find(jobs.DELIVERY, "2")
    await st.put("inbox", "config", cfg)
    cursor = await delivery_recovery.recover_deliveries()
    assert cursor == "excluded" and not await st.find(jobs.DELIVERY, "1")
    assert await delivery_recovery.recover_deliveries(cursor) == "free"
    assert (await st.find(jobs.DELIVERY, "2"))["state"] == "queued"


@pytest.mark.parametrize("project", ["SIM", "Veranda"])
@pytest.mark.parametrize("state", ["protected", "accepted"])
async def test_live_card_of_a_protected_project_gets_its_delivery_back(sqlite_db, project, state):
    await configure()
    live, foreign, unsent = task("live"), task("foreign"), task("unsent")
    live.project = foreign.project = unsent.project = project
    misses = {"Solo": {"count": 2, "at": jobs.stamp(utc_naive_now()), "binding": ["Solo", 1]}}
    await add(sqlite_db, live, event("live", "created", id=94), foreign, event("foreign", "created", id=95),
              unsent, event("unsent", "created", id=96))
    await st.put(jobs.DELIVERY, "94", {"id": "94", "room": "main", "task": "live", "state": state,
                                      "attempt": 3, "sent_at": "old", pickup_backoff.MISSES: misses})
    # A ticket of another card is not proof that this card was issued live.
    other = await st.put(jobs.DELIVERY, "95", {"id": "95", "room": "main", "task": "another", "state": state,
                                              "sent_at": "old"})
    # Without the boundary of the live intake an unsent ticket proves nothing either.
    silent = await st.put(jobs.DELIVERY, "96", {"id": "96", "room": "main", "task": "unsent", "state": state})
    await delivery_recovery.recover_deliveries()
    ticket = await st.find(jobs.DELIVERY, "94")
    assert ticket["state"] == "queued" and ticket["due"] and ticket["attempt"] == 6
    assert ticket.get(pickup_backoff.MISSES) == (misses if state == "protected" else None)
    assert await st.find(jobs.DELIVERY, "95") == other
    assert await st.find(jobs.DELIVERY, "96") == silent


@pytest.mark.parametrize("project", ["SIM", "Veranda"])
@pytest.mark.parametrize("ticket", [None, {"state": "protected"}, {"state": "reassigned", "attempt": 0}])
async def test_new_card_of_a_protected_project_is_delivered_without_the_first_request(sqlite_db, project, ticket):
    await configure()
    now = utc_naive_now()
    await st.put("inbox", "recovery", {"since": jobs.stamp(now - timedelta(days=1))})
    new, old = task("vera-inbox-7", created_at=now), task("vera-inbox-8", created_at=now - timedelta(days=2))
    for card in (new, old):
        card.project, card.title = project, "Личный текст"
        card.refs = [{"kind": "event", "ref": card.task_id.removeprefix("vera-inbox-")}]
    await add(sqlite_db, new, event(new.task_id, "created", id=97), old, event(old.task_id, "created", id=98))
    if ticket:
        for key, card in (("97", new), ("98", old)):
            await st.put(jobs.DELIVERY, key, {"id": key, "room": "main", "task": card.task_id, **ticket})
    untouched = await st.find(jobs.DELIVERY, "98")
    await delivery_recovery.recover_deliveries()
    assert (await st.find(jobs.DELIVERY, "97"))["state"] == "queued"
    assert await st.find(jobs.DELIVERY, "98") == untouched
    async with sqlite_db() as db:
        item = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "97"))
        await delivery._advance(db, item, await db.get(RoomTaskRow, ("main", new.task_id)), now)
        sent = (await db.scalars(select(RoomMessageRow))).all()
    assert item.body["state"] == "sent" and len(sent) == 1
    assert "Личный" not in sent[0].body and project not in sent[0].body and "Личный" not in str(item.body)


@pytest.mark.parametrize("proof", ["accepted_at", "issued", "request", "foreign_request"])
async def test_proof_of_live_issue_survives_waiting(sqlite_db, proof):
    await configure()
    card = task("live")
    card.project = "Veranda"
    await add(sqlite_db, card, event("live", "created", id=94))
    fact = {proof: True} if proof == "issued" else {proof: "old"} if proof == "accepted_at" else {}
    if not fact:
        request = selection.pickup_request("main", "live", "Acer_Inbox", "dot", attempt=3)
        if proof == "foreign_request":
            request["from_agent"] = "claude"
        await add(sqlite_db, RoomMessageRow(**request))
    await st.put(jobs.DELIVERY, "94", {"id": "94", "room": "main", "task": "live", "state": "protected",
                                      "attempt": 3, **fact})
    await delivery_recovery.recover_deliveries()
    ticket = await st.find(jobs.DELIVERY, "94")
    assert (ticket["state"] == "queued") == bool(ticket.get("issued")) == (proof != "foreign_request")


async def test_unanswered_automatic_delivery_uses_free_receiver_and_releases_old_slot(sqlite_db):
    now = utc_naive_now()
    await add(sqlite_db, task("current"), task("stale"),
              RoomMessageRow(room="main", message_id="old", from_agent="dot", from_session="Acer_Inbox", body="on"),
              RoomMessageRow(room="main", message_id="new", from_agent="dot", from_session="Acer_Vera", body="on"))
    async with sqlite_db() as db:
        stale = await db.get(RoomTaskRow, ("main", "stale"))
        stale.responsible = "Acer_Vera"
        waiting = ConsoleStudioItemRow(kind=jobs.DELIVERY, id="current", body={
            "id": "current", "room": "main", "task": "current", "at": jobs.stamp(now),
            "state": "sent", "target": "Acer_Inbox", "sent_at": jobs.stamp(now),
            "deadline": jobs.stamp(now + delivery_issue.ACK)})
        db.add(waiting)
        row = await db.get(RoomTaskRow, ("main", "current"))
        row.project = "Vera"
        row.next_action = "Переписка: подготовить ответ"
        await db.commit()
    assert (await selection.presence(now))[1] == {"acer_inbox": 1}
    assert not (await selection.presence(now + delivery_issue.ACK))[1]
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "current"))
        item = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "current"))
        candidate = await selection.select_executor("Vera", "reply", row.next_action, exclude=["Acer_Inbox"], skip_task=row.task_id)
        assert candidate[0] == "Acer_Vera", candidate
        assert await delivery_safety._safe(db, row)
        await delivery._advance(db, item, row, now + delivery_issue.ACK)
        assert row.responsible == "Acer_Vera" and row.lease_holder is None, str(item.body)
        assert item.body["target"] == "Acer_Vera" and item.body["unanswered"] == ["Acer_Inbox"]
        await delivery._advance(db, item, row, now + 2 * delivery_issue.ACK)
        assert row.responsible == "Acer_Vera" and item.body["state"] == "escalated"


async def test_room_next_keeps_an_unexpired_addressed_delivery_for_its_session(sqlite_db):
    intended = await register_instance(principal="dot", label="Acer_Inbox", session="Acer_Inbox")
    other = await register_instance(principal="other", label="Acer_Inbox", session="Acer_Inbox")
    now = utc_naive_now()
    await add(sqlite_db, task("reserved"), ConsoleStudioItemRow(kind=jobs.DELIVERY, id="reserved", body={
        "room": "main", "task": "reserved", "state": "sent", "target": "Acer_Inbox",
        "recipient": "dot", "deadline": jobs.stamp(now + delivery_issue.ACK),
    }))
    args = {"room": "main", "project": "Office", "lease_seconds": 120,
            "session": "Acer_Inbox", "account": None}
    assert await task_queue.next_task(**args, agent="other", instance=other["instance"]) is None
    claimed = await task_queue.next_task(**args, agent="dot", instance=intended["instance"])
    assert claimed and claimed["task_id"] == "reserved"


async def test_recover_only_cards_with_the_previous_intake_default(sqlite_db, monkeypatch):
    await configure()
    monkeypatch.delenv("OFFICE_AUTO_PICKUP", raising=False)
    old, named, paused = (task(key) for key in ("old", "named", "paused"))
    for row in (old, named, paused):
        row.auto_pickup = False
        row.waiting_reason = MANUAL
        row.responsible = DISPATCHER
        row.refs = [{"kind": "source", "ref": "office:dot:" + row.task_id}]
    named.waiting_reason = ASSIGNED
    await add(sqlite_db, old, named, paused, event("old", "created", id=81),
              event("named", "created", id=82), event("paused", "created", id=83),
              event("paused", "paused", agent="owner", data={"by": "owner"}))
    await delivery_recovery.recover_deliveries()
    assert (await st.find(jobs.DELIVERY, "81"))["state"] == "queued"
    assert await st.find(jobs.DELIVERY, "82") is None
    assert await st.find(jobs.DELIVERY, "83") is None
    async with sqlite_db() as db:
        rows = {row.task_id: row for row in await db.scalars(select(RoomTaskRow))}
        assert rows["old"].auto_pickup and rows["old"].waiting_reason is None
        assert rows["named"].waiting_reason == ASSIGNED
        assert not rows["paused"].auto_pickup


async def test_board_and_inbox_show_why_an_unaccepted_card_is_waiting(sqlite_db):
    from dashboard.console.inbox import feed
    from dashboard.console.queue_view import board_view

    now = utc_naive_now()
    row = task("vera-inbox-19")
    row.responsible = SERVER_DISPATCHER
    reason = "Сейчас нет свободного исполнителя на связи. Диспетчер повторит подбор."
    await add(sqlite_db, row, ConsoleStudioItemRow(kind=jobs.DELIVERY, id="19", body={
        "room": "main", "task": row.task_id, "state": "waiting_executor",
        "at": jobs.stamp(now), "target": SERVER_DISPATCHER, "reason": reason,
    }))
    item = next(item for item in (await board_view()).items if item.task_id == row.task_id)
    assert item.state == "unassigned" and item.attention_reason == reason and item.holder is None
    incoming = await feed.inbox("", "unclaimed", "", "")
    entry = next(entry for entry in incoming["items"] if entry.get("task", {}).get("task_id") == row.task_id)
    assert entry["task"]["attention_reason"] == reason and not entry["task"]["holder"]


@pytest.mark.parametrize("mode", ["elapsed", "later", "owner", "manual", "dependency"])
async def test_replay_due_timer_only_when_ready(sqlite_db, mode):
    await configure()
    now = utc_naive_now()
    row = task("timer", waiting_until=now + timedelta(minutes=1 if mode == "later" else -1),
               waiting_reason="observe")
    if mode == "owner":
        row.waiting_decision_owner = "owner"
    if mode == "manual":
        row.auto_pickup = False
    if mode == "dependency":
        row.depends_on = ["unfinished"]
    await add(sqlite_db, row, event("timer", "created", id=80))
    for _ in range(2):
        await delivery_recovery.recover_deliveries()
    async with sqlite_db() as db:
        current = await db.get(RoomTaskRow, ("main", "timer"))
        item = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "80"))
        assert (current.waiting_until is None) == (mode == "elapsed")
        assert bool(item) == (mode == "elapsed")
        assert not current.lease_holder


@pytest.mark.parametrize("state", ["waiting_executor", "waiting_model", "sent", "inflight"])
async def test_watchdog_recheck_preserves_inflight_delivery(sqlite_db, state):
    await configure()
    due = jobs.stamp(utc_naive_now() + timedelta(hours=1))
    body = {"room": "main", "task": "recheck", "state": state, "due": due, "attempt": 6}
    if state == "inflight":
        body.update(state="waiting_executor", fence="busy")
    await add(sqlite_db, task("recheck"), event("recheck", "created", id=93),
              ConsoleStudioItemRow(kind=jobs.DELIVERY, id="93", body=body))
    woke = await delivery_recovery.recheck_delivery("main", "recheck")
    async with sqlite_db() as db:
        item = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "93"))
        assert woke == (state in {"waiting_executor", "waiting_model"})
        assert (item.body["due"] < due) == woke and item.body["attempt"] == 6
        assert item.body.get("fence") == body.get("fence")


async def test_personal_direct_claim_has_same_guard_as_pull(sqlite_db):
    row = task("personal-check")
    row.project, row.responsible = "personal", SERVER_DISPATCHER
    await add(sqlite_db, row)
    with pytest.raises(tasks.TaskBusy, match="Личный контур"):
        await tasks.claim(room="main", task_id=row.task_id, agent="dot", session="Developer", lease_seconds=120)
    result = await tasks.claim(room="main", task_id=row.task_id, agent="claude-duet", lease_seconds=120)
    assert result["lease_holder"] == "claude-duet"


@pytest.mark.parametrize("delay", [9, 12])
@pytest.mark.parametrize("target", [SERVER_DISPATCHER, "Acer_Inbox"])
async def test_fallback_does_not_offer_to_server_itself(sqlite_db, target, delay):
    await configure()
    card = task("switch")
    card.responsible = target
    await add(sqlite_db, card, event("switch", "created", id=92))
    await delivery_recovery.recover_deliveries()
    start = utc_naive_now()
    for offset, live in ((0, False), (delay, True)):
        async with sqlite_db() as db:
            row = await db.get(RoomTaskRow, ("main", "switch"))
            item = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "92"))
            await delivery._advance(db, item, row, start + timedelta(seconds=offset), server_dispatcher=live)
            assert row.responsible == target and not row.lease_holder
            if target == SERVER_DISPATCHER:
                assert item.body["state"] == "waiting_executor"
                assert "deadline" not in item.body and "sent_at" not in item.body
                assert not await db.scalar(select(RoomMessageRow.id))
            else:
                assert item.body["state"] == "sent"
                assert item.body["deadline"] == jobs.stamp(start + delivery_issue.ACK)
            await db.commit()


async def test_live_dispatcher_takes_legacy_card_without_posting_to_old_agent(sqlite_db):
    await configure()
    now = utc_naive_now()
    backlog = task("legacy")
    backlog.responsible = LEGACY_DISPATCHER
    backlog.next_action = "Проверить сборку"
    await add(sqlite_db, backlog)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "legacy"))
        item = ConsoleStudioItemRow(kind=jobs.DELIVERY, id="legacy", body={
            "id": "legacy", "room": "main", "task": "legacy", "state": "escalated",
            "at": jobs.stamp(now), "target": LEGACY_DISPATCHER})
        await delivery._advance(db, item, row, now, server_dispatcher=True)
        assert row.responsible == SERVER_DISPATCHER and item.body["state"] == "waiting_executor"
        assert not await db.scalar(select(RoomMessageRow.id))
        db.add(item)
    await register_instance(principal="dot", label="Acer_Office", session="Acer_Office",
                            client_info={"executor_model": "gpt-6.2-sol"})
    await add(sqlite_db, RoomMessageRow(room="main", message_id="active-office", from_agent="dot",
              from_session="Acer_Office", body="on", created_at=now))
    async with sqlite_db() as db:
        item = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "legacy"))
        row = await db.get(RoomTaskRow, ("main", "legacy"))
        await delivery._advance(db, item, row, now + timedelta(seconds=30), server_dispatcher=True)
        assert row.responsible == "Acer_Office" and not row.lease_holder
        assert item.body["state"] == "sent"
        request = await db.scalar(select(RoomMessageRow).where(RoomMessageRow.task_id == "legacy"))
        assert request.body.startswith("Acer_Office") and request.to_agent == "dot"


@pytest.mark.parametrize("change", [None, "executor", "released", "old_release", "hand"])
async def test_a_failed_delivery_returns_by_hand_or_when_the_card_has_changed(sqlite_db, change):
    await configure()
    at = utc_naive_now() - timedelta(hours=1)
    card = task("stopped")
    await add(sqlite_db, card, event("stopped", "created", id=99, at=at - timedelta(hours=3)))
    body = {"id": "99", "room": "main", "task": "stopped", "state": FAILED, "sent_at": "old", "attempt": 3,
            "failures": 19, "failed_at": jobs.stamp(at), "failed_why": "сбой OSError",
            "failed_for": "Acer_Panel" if change == "executor" else "Acer_Inbox"}
    await st.put(jobs.DELIVERY, "99", body)
    if change in ("released", "old_release"):
        shift = timedelta(minutes=5 if change == "released" else -5)
        await add(sqlite_db, event("stopped", "released", at=at + shift))
    if change == "hand":
        assert await delivery_retry.retry_delivery("stopped") == {"queued": True}
    else:
        await delivery_recovery.recover_deliveries()
    ticket = await st.find(jobs.DELIVERY, "99")
    assert ticket["state"] == "queued" and ticket["due"] and ticket["attempt"] == 6
    assert not {"failed_at", "failures", "failed_for"} & ticket.keys()
    with pytest.raises(HTTPException):
        await delivery_retry.retry_delivery("stopped")


async def test_a_failure_remembers_the_executor_and_a_good_pass_forgets_it(sqlite_db):
    await configure()
    await add(sqlite_db, task("card"), event("card", "created", id=99))
    ticket = {"id": "99", "room": "main", "task": "card", "state": "queued", "at": jobs.stamp(utc_naive_now()),
              "fence": "f"}
    for _ in range(30):
        await st.put(jobs.DELIVERY, "99", ticket)
        await jobs.retry(jobs.DELIVERY, ticket, OSError("private"))
        saved = await st.find(jobs.DELIVERY, "99")
        assert saved["state"] == "queued" and saved["due"]
        ticket = {**saved, "fence": "f"}
    assert saved["failures"] == 30
    assert saved["failed_for"] == "Acer_Inbox" and saved["error"] == "OSError"
    async with sqlite_db() as db:
        item = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "99"))
        row = await db.get(RoomTaskRow, ("main", "card"))
        now = utc_naive_now()
        await delivery._advance(db, item, row, now)
        assert item.body["state"] == "sent"
        jobs.finish(item, "sent", due=now)
        assert not {"failures", "error", "retry_since", "failed_for"} & item.body.keys()
