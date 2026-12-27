"""An archived or long silent executor is neither responsible for open cards nor asked to check them."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from dashboard.absent_responsible import ACTION, replace_absent
from dashboard.watchdog_blocked import dispatch_blocked
from office_pm_helpers import coordinator_on, quota
from room_kit import signal_key
from sqlalchemy import select
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.inbox.delivery import coordinator, selection
from vera_shared.office import live_signal
from vera_shared.office.absence import presence_of
from vera_shared.office.dispatcher_names import SERVER_DISPATCHER
from vera_shared.office.pm_owner_choice import ISSUED, PM_WAITING_ASSIGNEE
from vera_shared.office.pm_presence import KEY
from vera_shared.office.pm_recovery import recover, worth_locking
from vera_shared.room import questions, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.room.session_forget import forget_silent
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.task_queue import next_task
from vera_shared.room.task_wait import wait
from vera_shared.room.tasks import claim
from vera_shared.room.wait_link import WAIT_PIN_CLEARED
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
PM = selection.PM
DAYS = timedelta(days=3)


async def _register(sqlite_db, session, principal="dot", silent=DAYS, **info):
    issued = await register_instance(principal=principal, session=session, label=session)
    async with sqlite_db() as db:
        row = await db.get(Instance, issued["instance_id"])
        row.last_seen_at = utc_naive_now() - silent
        row.client_info = {**row.client_info, **info}
    return issued


async def _card(sqlite_db, key="card", **fields):
    values = {"title": "Работа", "status": "open", "created_by": "claude", "project": "muai", "responsible": PM,
              "auto_pickup": True, "personal": False, **fields}
    async with sqlite_db() as db:
        db.add(RoomTaskRow(room="main", task_id=key, **values))


async def _all_coordinators_gone(sqlite_db):
    for name in (PM, "Acer_Dispatcher"):
        await _register(sqlite_db, name)


async def _state(sqlite_db, key="card"):
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", key))
        return {column.name: getattr(row, column.name) for column in RoomTaskRow.__table__.columns}


async def _messages(sqlite_db):
    async with sqlite_db() as db:
        return list(await db.scalars(select(RoomMessageRow).order_by(RoomMessageRow.id)))


async def test_automatic_card_returns_to_the_pool_and_is_issued(sqlite_db):
    await _register(sqlite_db, PM)
    await _card(sqlite_db)
    before = await _state(sqlite_db)
    assert await replace_absent() == ["card"]
    assert await _state(sqlite_db) == {**before, "responsible": SERVER_DISPATCHER}
    async with sqlite_db() as db:
        event = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "card"))
        assert event.data == {"action": ACTION, "previous": PM, "responsible": SERVER_DISPATCHER}
    assert await replace_absent() == []
    taken = await next_task(room="main", agent="claude", project=None, lease_seconds=600, session="Dev", account=None)
    assert taken["task_id"] == "card" and taken["lease_holder"] == "claude"


async def test_live_lease_stays_and_its_holder_becomes_responsible(sqlite_db):
    await _register(sqlite_db, PM)
    await _card(sqlite_db)
    await claim(room="main", task_id="card", agent="claude", session="Dev", lease_seconds=3600)
    before = await _state(sqlite_db)
    assert await replace_absent() == ["card"]
    assert await _state(sqlite_db) == {**before, "responsible": "Dev"}


async def test_absent_pm_assignment_returns_to_pm_selection(sqlite_db):
    await _register(sqlite_db, "Dev", "claude")
    await _card(sqlite_db, created_by="office_dashboard", responsible="Dev", project="Vera")
    async with sqlite_db() as db:
        db.add(ConsoleStudioItemRow(kind="office_pm", id="card", body={
            "state": "ready", "stage": ISSUED, "project": "Vera", "responsible": "Dev", "access_required": True,
            "executor_principal": "claude", "executor_instance": "original", "executor_epoch": 2,
        }))
    assert await replace_absent() == ["card"]
    assert (await _state(sqlite_db))["responsible"] == PM_WAITING_ASSIGNEE
    async with sqlite_db() as db:
        item = await db.get(ConsoleStudioItemRow, ("office_pm", "card"))
        assert item.body["responsible"] == PM_WAITING_ASSIGNEE
        assert all(item.body[key] is None for key in ("executor_principal", "executor_instance", "executor_epoch"))
    assert await replace_absent() == []


@pytest.mark.parametrize("wait", [
    {"waiting_until": utc_naive_now() + timedelta(days=2), "waiting_reason": "Замер"},
    {"waiting_decision_owner": "owner", "waiting_reason": "Решение владельца"},
    {"depends_on": ["other"], "status": "blocked"},
    {"refs": [{"kind": "pr", "ref": "zapleoceo/muai#1"}], "waiting_reason": "CI",
     "waiting_until": utc_naive_now() + timedelta(hours=1)},
])
async def test_a_real_wait_clears_only_the_proven_pin_and_fences_it(sqlite_db, wait):
    await _register(sqlite_db, PM)
    await _card(sqlite_db, created_by="office_dashboard", fencing_token=7, **wait)
    async with sqlite_db() as db:
        db.add(ConsoleStudioItemRow(kind="office_pm", id="card", body={
            "state": "ready", "project": "muai", "responsible": PM, "executor_principal": "dot",
        }))
        await record_event(db, room="main", task_id="card", agent="office_dashboard",
                           kind="qa_required", source_kind="service", data={"qa_required": True})
    before = await _state(sqlite_db)
    assert await replace_absent() == ["card"]
    assert await _state(sqlite_db) == {**before, "responsible": None, "fencing_token": 8}
    assert await replace_absent() == []
    async with sqlite_db() as db:
        events = list(await db.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "card")
                                       .order_by(RoomTaskEventRow.id)))
        assert [event.kind for event in events] == ["qa_required", "watchdog_action"]
        assert events[-1].data == {"action": WAIT_PIN_CLEARED, "previous": PM, "previous_fence": 7}
        assert events[-1].fencing_token == 8
    assert await next_task(room="main", agent="claude", project=None, lease_seconds=600, session="Dev",
                           account=None) is None
    if wait.get("waiting_reason") == "Замер":
        after = wait["waiting_until"] + timedelta(seconds=1)
        async with sqlite_db() as db:
            row = await db.get(RoomTaskRow, ("main", "card"))
            label = (await attention_map(db, [row], after))["main", "card"]
            assert await recover(db, row, label, after)
            assert row.status == "open" and row.waiting_until is None and row.responsible is None


async def test_pin_cleanup_keeps_owner_wait_until_the_answer_and_fences_the_parked_holder(sqlite_db):
    parked = await _register(sqlite_db, "Parked", "claude")
    ident = parked["instance"]
    await _card(sqlite_db, created_by="office_dashboard", responsible="Parked", priority=2)
    key = {"room": "main", "task_id": "card"}
    held = await claim(**key, agent="claude", instance=ident, session="Parked", lease_seconds=600)
    holder = {**key, "agent": "claude", "instance": ident, "fencing_token": held["fencing_token"]}
    qid = (await questions.ask(**holder, question="Какой вариант?"))["qid"]
    await wait(**holder, reason="Ждём решения владельца", until_seconds=3600, decision_owner="owner")
    waiting = await _state(sqlite_db)
    now = utc_naive_now()
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "card"))
        row.lease_until = now - timedelta(seconds=1)
        (await db.get(Instance, parked["instance_id"])).last_seen_at = now - DAYS
        db.add(ConsoleStudioItemRow(kind="office_pm", id="card", body={
            "state": "ready", "project": "muai", "responsible": "Parked", "executor_principal": "claude",
        }))

    assert await replace_absent(now) == ["card"]
    cleaned = await _state(sqlite_db)
    assert (cleaned["responsible"], cleaned["waiting_decision_owner"], cleaned["waiting_reason"]) == (
        None, "owner", waiting["waiting_reason"])
    assert cleaned["waiting_until"] == waiting["waiting_until"]
    assert cleaned["lease_holder"] == "claude" and cleaned["fencing_token"] == holder["fencing_token"] + 1
    # The expired raw lease is still present, so the increment, not a missing holder, rejects the old write.
    with pytest.raises(tasks.StaleLease, match="no lease"):
        await tasks.update(**holder, note="Устаревшая запись")
    pick = {"room": "main", "agent": "codex", "session": "Other", "project": "muai", "account": None,
            "lease_seconds": 600}
    assert await next_task(**pick) is None

    _, requeued = await questions.answer(**key, qid=qid, text="Первый вариант")
    assert requeued
    resumed = await _state(sqlite_db)
    assert (resumed["status"], resumed["waiting_until"], resumed["waiting_decision_owner"]) == ("open", None, None)
    taken = await next_task(**pick)
    assert taken["task_id"] == "card" and taken["fencing_token"] > cleaned["fencing_token"]
    assert [q["qid"] for q in taken["answered_questions"]] == [qid]
    assert await replace_absent(now) == []


async def test_wait_cleanup_keeps_unproven_manual_or_active_pins(sqlite_db):
    now = utc_naive_now()
    await _register(sqlite_db, PM)
    offer_executor = (await _register(sqlite_db, "Offered", silent=timedelta(0)))["instance_id"]
    keys = ("unproven", "manual", "lease", "review", "delivery", "handoff", "paused",
            "ci", "attested", "broker", "recovery", "release", "offer")
    for key in keys:
        await _card(sqlite_db, key, created_by="office_dashboard", status="blocked", fencing_token=4,
                    waiting_until=now + DAYS, waiting_reason="Внешняя зависимость")
    async with sqlite_db() as db:
        db.add(quota(offer_executor))
        for key in keys[1:]:
            db.add(ConsoleStudioItemRow(kind="office_pm", id=key, body={
                "state": "ready", "project": "muai", "responsible": PM, "executor_principal": "dot",
            }))
        await record_event(db, room="main", task_id="manual", agent="owner", kind="metadata_updated",
                           source_kind="human", data={"before": {"responsible": None}, "after": {"responsible": PM}})
        row = await db.get(RoomTaskRow, ("main", "lease"))
        row.lease_holder, row.lease_until = "claude", now + DAYS
        row = await db.get(RoomTaskRow, ("main", "handoff"))
        row.pending_handoff_to = "claude"
        await record_event(db, room="main", task_id="review", agent="claude", kind="qa_submitted")
        await record_event(db, room="main", task_id="ci", agent="claude", kind="waiting",
                           fencing_token=4, text="Внешняя зависимость", data={
                               "ci": {"repo": "muai", "pr": 42, "check": "test", "head_sha": "a" * 40},
                           })
        await record_event(db, room="main", task_id="attested", agent="service", kind="delegated_attestation")
        await record_event(db, room="main", task_id="broker", agent="broker-claude", kind="progress",
                           fencing_token=4, data={"broker_run": {"state": "submitting", "key": "fixture"}})
        (await db.get(RoomTaskRow, ("main", "recovery"))).recovery_hold = True
        (await db.get(RoomTaskRow, ("main", "release"))).waiting_reason = (
            "Выпуск PR https://github.com/zapleoceo/muai/pull/42")
        db.add(OfficeOfferRow(offer_id="wait-offer", room="main", task_id="offer", executor_id=offer_executor,
                              round=1, offer_epoch=4, state="sent", expires_at=now + DAYS))
        db.add(ConsoleStudioItemRow(kind="inbox_delivery", id="delivery", body={
            "room": "main", "task": "delivery", "state": "sent", "deadline": (now + DAYS).isoformat(),
        }))
    await pause_by_owner(room="main", task_id="paused", reason="Пауза владельца")
    before = {key: await _state(sqlite_db, key) for key in keys}
    assert await replace_absent(now) == []
    assert {key: await _state(sqlite_db, key) for key in keys} == before


@pytest.mark.parametrize("kind", ["waiting", "blocked"])
async def test_pin_cleanup_carries_only_the_current_dependency_event(sqlite_db, kind):
    now = utc_naive_now()
    reason = "depends_on=dependency"
    wait = ({"waiting_until": now + DAYS, "waiting_reason": reason}
            if kind == "waiting" else {"status": "blocked"})
    await _register(sqlite_db, PM)
    await _card(sqlite_db, "dependency", responsible=None)
    originals = {}
    for key, fence in (("current", 7), ("stale", 6)):
        await _card(sqlite_db, key, created_by="office_dashboard", fencing_token=7,
                    depends_on=["dependency"], **wait)
        async with sqlite_db() as db:
            db.add(ConsoleStudioItemRow(kind="office_pm", id=key, body={
                "state": "ready", "project": "muai", "responsible": PM, "executor_principal": "dot",
            }))
            event = await record_event(db, room="main", task_id=key, agent="claude", kind=kind,
                                       text=reason, at=now, fencing_token=fence,
                                       data={"until_seconds": int(DAYS.total_seconds())} if kind == "waiting" else None)
            originals[key] = event.id
    assert await replace_absent(now) == ["current", "stale"]
    async with sqlite_db() as db:
        dep = await db.get(RoomTaskRow, ("main", "dependency"))
        dep.status = "done"
        await record_event(db, room="main", task_id="dependency", agent="claude", kind="done", at=now)
    async with sqlite_db() as db:
        rows = [await db.get(RoomTaskRow, ("main", key)) for key in originals]
        labels = await attention_map(db, rows, now)
        assert await worth_locking(db, rows, labels, now) == ({"current", "stale"} if kind == "waiting" else {"current"})
        assert await recover(db, rows[0], labels["main", "current"], now)
        assert await recover(db, rows[1], labels["main", "stale"], now) is None
        assert rows[0].status == "open" and rows[0].waiting_until is None and rows[0].fencing_token == 8
        for key, fence in (("current", 7), ("stale", 6)):
            original = await db.get(RoomTaskEventRow, originals[key])
            marker = await db.scalar(select(RoomTaskEventRow).where(
                RoomTaskEventRow.task_id == key, RoomTaskEventRow.data["action"].as_string() == WAIT_PIN_CLEARED))
            assert (original.kind, original.text, original.fencing_token) == (kind, reason, fence)
            assert marker.data.get("carried") == ({kind: original.id} if key == "current" else None)


async def test_the_timer_of_the_silent_session_is_left_to_its_own_return(sqlite_db):
    await _register(sqlite_db, "Dev", "claude")
    await _card(sqlite_db, responsible="Dev", holder_session="Dev", status="in_progress", auto_pickup=False,
                waiting_until=utc_naive_now() + timedelta(days=2), waiting_reason="Замер")
    assert await replace_absent() == []


async def test_manual_card_gets_a_coordinator_who_can_take_it(sqlite_db):
    await _all_coordinators_gone(sqlite_db)
    await _card(sqlite_db, auto_pickup=False)
    assert await replace_absent() == []  # nobody to name yet, and the card must not lose its last name
    dot = await _register(sqlite_db, "DOT", silent=timedelta(hours=2))
    assert await replace_absent() == ["card"]
    assert (await _state(sqlite_db))["responsible"] == "DOT"
    assert await next_task(room="main", agent="claude", project=None, lease_seconds=600, session="Dev",
                           account=None) is None
    taken = await next_task(room="main", agent="dot", project=None, lease_seconds=600, session="DOT", account=None,
                            instance=dot["instance"])
    assert taken["task_id"] == "card"


async def test_personal_owner_chosen_final_and_unknown_names_stay(sqlite_db):
    await _register(sqlite_db, PM)
    await _card(sqlite_db, "private", personal=True)
    await _card(sqlite_db, "done", status="done")
    await _card(sqlite_db, "person", responsible="Дмитрий")
    await _card(sqlite_db, "chosen")
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="chosen", kind="metadata_updated", agent="owner",
                           source_kind="human", data={"before": {"responsible": None}, "after": {"responsible": PM}})
    assert await replace_absent() == []


async def test_presence_counts_the_day_the_archive_and_unregistered_writers(sqlite_db):
    now = utc_naive_now()
    hour = timedelta(hours=1)
    await _register(sqlite_db, "Day", silent=23 * hour)
    await _register(sqlite_db, "Old", silent=25 * hour)
    await _register(sqlite_db, "Answered", silent=2 * hour, **{KEY: {"epoch": 1, "status": "archived"}})
    await _register(sqlite_db, "Quiet", silent=2 * hour, **{KEY: {"epoch": 1, "status": "offline"}})
    await _register(sqlite_db, "Writer")
    await _message(sqlite_db, "Claude Duet", agent="claude-duet", ago=DAYS)  # A signature, never a registration.
    async with sqlite_db() as db:
        db.add(RoomMessageRow(room="main", message_id="m", from_agent="dot", from_session="Writer", body="b",
                              status="info", created_at=now - hour))
    async with sqlite_db() as db:
        found = await presence_of(db, ["Day", "Old", "Answered", "Quiet", "Writer", "Nobody", "Claude Duet"], now)
    assert found == {"Day": True, "Old": False, "Answered": False, "Quiet": True, "Writer": True}


async def test_the_watchdog_writes_to_the_present_stand_in_and_never_to_the_archive(sqlite_db):
    await _all_coordinators_gone(sqlite_db)
    await _register(sqlite_db, "Mail", "claude-duet", silent=timedelta(hours=3))
    past = utc_naive_now() - timedelta(hours=1)
    await _card(sqlite_db, "stuck", project="Vera", status="blocked", responsible=None, updated_at=past)
    assert await dispatch_blocked() == ["stuck"]
    assert await pm.reconcile_office(utc_naive_now() + timedelta(minutes=20)) == ["stuck"]
    messages = await _messages(sqlite_db)
    assert {(m.to_agent, m.body.split(",")[0]) for m in messages} == {("claude-duet", "claude-duet")}
    assert len(messages) == 2 and (await _state(sqlite_db, "stuck"))["responsible"] == "claude-duet"


async def test_nobody_is_written_to_until_a_coordinator_returns(sqlite_db):
    await _all_coordinators_gone(sqlite_db)
    past = utc_naive_now() - timedelta(hours=1)
    await _card(sqlite_db, "stuck", project="Vera", status="blocked", responsible=None, updated_at=past)
    now = utc_naive_now()
    async with sqlite_db() as db:
        assert await coordinator.choose(db, now, PM) == ("", False, "", "")
    assert await dispatch_blocked(now) == []
    assert await pm.reconcile_office(now) == ["stuck"]
    assert await pm.reconcile_office(now + timedelta(hours=3)) == []
    assert await _messages(sqlite_db) == []
    async with sqlite_db() as db:
        texts = list(await db.scalars(select(RoomTaskEventRow.text).where(RoomTaskEventRow.task_id == "stuck")))
    assert len(texts) == 1 and "Сообщение не отправлено" in texts[0]
    await coordinator_on(sqlite_db, now + timedelta(hours=4))
    assert await pm.reconcile_office(now + timedelta(hours=4)) == ["stuck"]
    assert [m.body.split(",")[0] for m in await _messages(sqlite_db)] == [PM]


async def test_a_new_card_without_an_executor_goes_to_the_pool_once_the_coordinator_is_gone(sqlite_db):
    assert (await selection.select_executor("Vera", "tech", "Работа"))[0] == PM
    await _register(sqlite_db, PM)
    assert (await selection.select_executor("Vera", "tech", "Работа"))[:2] == (SERVER_DISPATCHER, None)


async def test_a_removed_coordinator_stays_absent(sqlite_db):
    """Its registration is gone. Only the history of Room still says that the name was a session."""
    issued = await _register(sqlite_db, PM)
    await _register(sqlite_db, "Acer_Dispatcher")
    old = utc_naive_now() - DAYS
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="past", kind="claimed", agent="dot", session=PM, at=old)
        db.add(RoomMessageRow(room="main", message_id="old", from_agent="dot", from_session="Acer_Dispatcher", body="b",
                              status="info", created_at=old))
    assert (await forget_silent())["sessions"] == 2
    async with sqlite_db() as db:
        assert await db.get(Instance, issued["instance_id"]) is None
        assert await presence_of(db, [PM, "Acer_Dispatcher", "Дмитрий"], utc_naive_now()) == {
            PM: False, "Acer_Dispatcher": False}
        assert await coordinator.choose(db, utc_naive_now(), PM) == ("", False, "", "")
    assert (await selection.select_executor("Vera", "tech", "Работа"))[:2] == (SERVER_DISPATCHER, None)
    await _card(sqlite_db)
    assert await replace_absent() == ["card"]
    assert (await _state(sqlite_db))["responsible"] == SERVER_DISPATCHER
    await _register(sqlite_db, PM, silent=timedelta(0))  # It came back under its own name.
    async with sqlite_db() as db:
        assert await presence_of(db, [PM], utc_naive_now()) == {PM: True}


async def _message(sqlite_db, session, *, agent="dot", ago=timedelta(hours=1)):
    async with sqlite_db() as db:
        db.add(RoomMessageRow(room="main", message_id=f"{agent}-{session}-{ago}", from_agent=agent, from_session=session,
                              body="b", status="info", created_at=utc_naive_now() - ago))


async def _here(sqlite_db, *names):
    async with sqlite_db() as db:
        return await presence_of(db, names, utc_naive_now())


async def test_a_message_from_before_the_archive_does_not_restore_presence(sqlite_db):
    issued = await _register(sqlite_db, PM, silent=timedelta(minutes=5), **{KEY: {"epoch": 1, "status": "archived"}})
    await _message(sqlite_db, PM)
    assert await _here(sqlite_db, PM) == {PM: False}
    await _card(sqlite_db)
    assert await replace_absent() == ["card"]
    await register_instance(principal="dot", session=PM, label=PM, resume=issued["instance"])
    assert await _here(sqlite_db, PM) == {PM: True}  # The mark belongs to the previous epoch.


async def test_a_message_from_before_the_removal_does_not_restore_presence(sqlite_db):
    issued = await _register(sqlite_db, PM)
    await _message(sqlite_db, PM)
    async with sqlite_db() as db:
        await db.delete(await db.get(Instance, issued["instance_id"]))
    assert await _here(sqlite_db, PM) == {PM: False}
    await register_instance(principal="dot", session=PM, label=PM)
    assert await _here(sqlite_db, PM) == {PM: True}


async def test_another_live_session_of_the_account_is_not_this_one(sqlite_db):
    await _register(sqlite_db, PM)
    await _register(sqlite_db, "Other", silent=timedelta(0))
    await _message(sqlite_db, "Other")
    await _message(sqlite_db, PM, agent="claude")
    assert await _here(sqlite_db, PM, "Other") == {PM: False, "Other": True}
    assert (await forget_silent())["sessions"] == 1
    assert await _here(sqlite_db, PM, "Other") == {PM: False, "Other": True}


async def test_an_old_client_that_only_writes_is_neither_removed_nor_absent(sqlite_db):
    issued = await _register(sqlite_db, "Writer")
    await _message(sqlite_db, "Writer")
    await _card(sqlite_db, responsible="Writer")
    assert await forget_silent() == {}
    assert await _here(sqlite_db, "Writer") == {"Writer": True}
    assert await replace_absent() == []
    async with sqlite_db() as db:
        assert await db.get(Instance, issued["instance_id"]) is not None


@pytest.mark.parametrize("archived", [False, True])
async def test_a_responsible_whose_program_signals_is_not_replaced(sqlite_db, archived):
    """Days of work without one Office call, even after its manager answered that it is archived."""
    issued = await _register(sqlite_db, "Dev", "claude", **(
        {KEY: {"epoch": 1, "status": "archived"}} if archived else {}))
    await _card(sqlite_db, responsible="Dev")
    before = await _state(sqlite_db)
    await live_signal.record({signal_key(issued): "working"}, "claude")
    assert await _here(sqlite_db, "Dev") == {"Dev": True}
    assert await replace_absent() == [] and await _state(sqlite_db) == before
    async with sqlite_db() as db:
        row = await db.get(Instance, issued["instance_id"])
        row.client_info = {**row.client_info, live_signal.KEY: {
            "state": "working", "beat": (utc_naive_now() - timedelta(hours=25)).isoformat()}}
    assert await replace_absent() == ["card"]


async def test_the_journal_names_both_as_people_see_them(sqlite_db):
    issued = await register_instance(principal="claude", session="claude-mail-20261220", label="Разбор почты")
    async with sqlite_db() as db:
        (await db.get(Instance, issued["instance_id"])).last_seen_at = utc_naive_now() - DAYS
    await _card(sqlite_db, responsible="claude-mail-20261220")
    assert await replace_absent() == ["card"]
    async with sqlite_db() as db:
        event = await db.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "card"))
    assert event.text == ("Claude: Разбор почты в архиве или не на связи больше суток. Ответственный теперь Диспетчер.")
    assert event.data["previous"] == "claude-mail-20261220"
