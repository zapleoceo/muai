"""A silent executor is removed with its traces, its open cards go back to the queue, its return is one plain hello."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard import watchdog_loop
from dashboard.absent_responsible import replace_absent
from room_kit import signal_key
from sqlalchemy import func, select, update
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_access import (
    OfficeAccessProbeRow,
    OfficeAccessResultRow,
)
from vera_shared.db.models_office_offers import OfficeOfferRow as Offer
from vera_shared.db.models_office_registry import (
    OfficeExecutorEventRow,
    OfficeExecutorReportRow,
    OfficeProbeRow,
)
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import live_signal
from vera_shared.office.absence import presence_of
from vera_shared.office.executors.broker_account_store import ACCOUNT_KEY
from vera_shared.office.name_book import remember_name
from vera_shared.room import (
    handoff,
    questions,
    session_forget,
    task_progress,
    tasks,
)
from vera_shared.room.lease_check import StaleInstance, _digest, resolve_instance
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.lease_names import RegistrationConflict
from vera_shared.room.lease_recovery import REVOKED_KEY
from vera_shared.room.session_forget import SILENT_AFTER, forget_silent
from vera_shared.room.source_kind import HUMAN
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
LONG = SILENT_AFTER.total_seconds() / 3600 + 1
ROWS = (OfficeExecutorEventRow, OfficeExecutorReportRow, OfficeProbeRow, Offer)


async def _quiet(sqlite_db, issued, hours=LONG):
    async with sqlite_db() as db:
        at = utc_naive_now() - timedelta(hours=hours)
        await db.execute(update(Instance).where(Instance.instance_id == issued["instance_id"]).values(last_seen_at=at))
        await db.execute(update(Reg).where(Reg.executor_id == issued["instance_id"]).values(last_seen_at=at))
        await db.commit()
    return issued


async def _enter(sqlite_db, principal="codex", hours=LONG, status=None, **kw):
    issued = await register_instance(principal=principal, **kw)
    if status:
        async with sqlite_db() as db:
            db.add(Reg(executor_id=issued["instance_id"], principal=principal, epoch=1, runtime="r", machine="m",
                       status=status))
            await db.commit()
    return await _quiet(sqlite_db, issued, hours)


async def _claim(sqlite_db, issued, *, lease_ago=LONG, session="Dev", task="work", **fields):
    held = await tasks.claim(room="main", task_id=task, agent=issued["principal"], title="Работа",
                             lease_seconds=600, session=session, instance=issued["instance"])
    async with sqlite_db() as db:
        row = await db.get(Task, ("main", task))
        for name, value in {"lease_until": utc_naive_now() - timedelta(hours=lease_ago), **fields}.items():
            setattr(row, name, value)
        await db.commit()
    return held


async def _left(sqlite_db):
    async with sqlite_db() as db:
        return set(await db.scalars(select(Instance.instance_id)))


async def _task(sqlite_db, task="work"):
    async with sqlite_db() as db:
        return await db.get(Task, ("main", task))


async def test_a_silent_session_goes_with_all_its_traces_and_the_card_history_stays(sqlite_db, monkeypatch):
    gone = await _enter(sqlite_db, session="Dev", label="Acer Dev", status="offline")
    ident, now = gone["instance_id"], utc_naive_now()
    await _claim(sqlite_db, gone, status="done")
    binding = {"room": "main", "project_key": "muai", "workspace_id": "w", "repo": "r", "principal": "codex",
               "instance_id": ident, "machine": "m", "epoch": 1, "grant_version": 1}
    binding = {k: v for k, v in binding.items() if k in OfficeAccessProbeRow.__table__.columns}
    async with sqlite_db() as db:
        db.add_all([
            OfficeExecutorEventRow(executor_id=ident, kind="hello"), OfficeExecutorReportRow(executor_id=ident, body={}),
            OfficeProbeRow(probe_id="p", executor_id=ident, epoch=1, challenge_sha256="0", expires_at=now),
            Offer(offer_id="o", room="main", task_id="work", executor_id=ident, round=1, offer_epoch=1,
                  state="expired", expires_at=now),
            OfficeAccessProbeRow(**binding, nonce_sha256="n", issued_at=now, expires_at=now),
            OfficeAccessResultRow(**binding, nonce_sha256="n", verified_at=now, expires_at=now)])
        await db.commit()
        events = await db.scalar(select(func.count()).select_from(Event))
    monkeypatch.setenv("OFFICE_FORGET_SESSIONS", "on")
    await watchdog_loop.forget_pass()
    async with sqlite_db() as db:
        for model in (Instance, Reg, *ROWS, OfficeAccessProbeRow, OfficeAccessResultRow):
            assert await db.scalar(select(func.count()).select_from(model)) == 0, model
        assert await db.scalar(select(func.count()).select_from(Event)) == events
        claimed = await db.scalar(select(Event).where(Event.kind == "claimed"))
    assert (claimed.agent, claimed.session) == ("codex", "Dev")  # The executor is still named.
    assert await forget_silent() == {}


async def test_only_long_silence_counts_and_a_lease_moves_its_start(sqlite_db):
    recent = await _enter(sqlite_db, hours=47, session="Daily")
    reported = await _enter(sqlite_db, session="Report", status="offline")
    async with sqlite_db() as db:
        await db.execute(update(Reg).values(last_seen_at=utc_naive_now()))
        await db.commit()
    live, ended = await _enter(sqlite_db, session="Live"), await _enter(sqlite_db, session="Ended")
    await _claim(sqlite_db, live, lease_ago=-1, session="Live", task="a")
    await _claim(sqlite_db, ended, lease_ago=1, session="Ended", task="b")
    for one in (live, ended):
        await _quiet(sqlite_db, one)
    offered = await _enter(sqlite_db, session="Offered", status="offline")
    async with sqlite_db() as db:
        db.add(Offer(offer_id="o", room="main", task_id="a", executor_id=offered["instance_id"], round=1, offer_epoch=1,
                     state="sent", expires_at=utc_naive_now() + timedelta(minutes=5)))
        await db.commit()
    assert await forget_silent() == {}
    assert await _left(sqlite_db) == {x["instance_id"] for x in (recent, reported, live, ended, offered)}
    assert (await _task(sqlite_db, "a")).holder_instance == live["instance_id"]


@pytest.mark.parametrize("name", ["DOT", "dot", "claude-duet", "Claude Duet", "Duet", "owner", "Dima"])
async def test_names_with_rights_never_expire(sqlite_db, name):
    await _enter(sqlite_db, "dot", hours=1000, session=name, label=name)
    assert await forget_silent() == {}
    with pytest.raises(RegistrationConflict):
        await register_instance(principal="dot", session=name)


async def test_owner_ban_never_expires(sqlite_db):
    banned = await _enter(sqlite_db, hours=1000, session="Off", status="disabled")
    assert await forget_silent() == {}
    assert await _left(sqlite_db) == {banned["instance_id"]}


async def test_an_open_card_returns_to_the_queue_with_what_was_done(sqlite_db):
    gone = await _enter(sqlite_db, session="Dev", label="Dev")
    held = await _claim(sqlite_db, gone, lease_ago=-1)
    for text in ("Открыт https://github.com/zapleoceo/muai/pull/700, ветка claude/fix-list-20261220", "Осталась проверка"):
        await task_progress.progress(room="main", task_id="work", agent="codex", result=text,
                                     fencing_token=held["fencing_token"], instance=gone["instance"])
    await _claim(sqlite_db, gone, responsible="Dev", auto_pickup=False)
    await _quiet(sqlite_db, gone)
    assert await forget_silent() == {"sessions": 1, "cards": 1}
    row = await _task(sqlite_db)
    assert (row.status, row.auto_pickup, row.responsible) == ("open", True, None)
    assert (row.lease_holder, row.lease_until, row.holder_session, row.holder_instance) == (None,) * 4
    for part in ("/pull/700", "claude/fix-list-20261220", "Осталась проверка"):
        assert part in row.last_progress_text
    async with sqlite_db() as db:
        event = await db.scalar(select(Event).where(Event.kind == "watchdog_action"))
    assert "Исполнитель Codex " in event.text and "/pull/700" in event.text
    assert event.data["previous_holder"] == "codex"
    fresh = await register_instance(principal="claude", session="Next")
    taken = await tasks.claim(room="main", task_id="work", agent="claude", lease_seconds=600, session="Next",
                              instance=fresh["instance"])
    assert taken["fencing_token"] > held["fencing_token"]


async def test_a_question_a_block_and_a_ban_on_pickup_survive_the_return(sqlite_db):
    gone = await _enter(sqlite_db, session="Dev")
    asked = await _claim(sqlite_db, gone, lease_ago=-1, task="asked")
    await questions.ask(room="main", task_id="asked", agent="codex", fencing_token=asked["fencing_token"],
                        question="Какой вариант выбрать?", instance=gone["instance"])
    await _claim(sqlite_db, gone, task="asked")
    await _claim(sqlite_db, gone, task="stuck", status="blocked")
    await _claim(sqlite_db, gone, task="manual", auto_pickup=False)
    async with sqlite_db() as db:
        await record_event(db, room="main", task_id="manual", kind="start_approved", agent="owner",
                           source_kind=HUMAN, data={"auto_pickup": "off"})
        await db.commit()
    await _quiet(sqlite_db, gone)
    async with sqlite_db() as db:
        await db.execute(update(Task).values(lease_until=utc_naive_now() - timedelta(hours=LONG)))
        await db.commit()
    assert await forget_silent() == {"sessions": 1, "cards": 3}
    rows = {name: await _task(sqlite_db, name) for name in ("asked", "stuck", "manual")}
    assert {name: row.status for name, row in rows.items()} == {
        "asked": "blocked", "stuck": "blocked", "manual": "open"}
    assert not any(row.lease_holder or row.holder_instance for row in rows.values())
    assert not rows["manual"].auto_pickup


@pytest.mark.parametrize("mark", [{"personal": True}, {"personal": None, "project": "family"}])
async def test_a_personal_card_is_not_touched(sqlite_db, mark):
    gone = await _enter(sqlite_db, session="Dev")
    await _claim(sqlite_db, gone, responsible="Dev", auto_pickup=False, lease_ago=LONG)
    async with sqlite_db() as db:
        await db.execute(update(Task).values(**mark))
        await db.commit()
    await _quiet(sqlite_db, gone)

    async def state():
        row = await _task(sqlite_db)
        return {column.name: getattr(row, column.name) for column in Task.__table__.columns}

    before = await state()
    assert await forget_silent() == {"sessions": 1, "cards": 0}
    assert await state() == before and before["holder_instance"] == gone["instance_id"]


@pytest.mark.parametrize("wait", [
    {"status": "blocked"},
    {"waiting_until": utc_naive_now() + timedelta(days=2), "waiting_reason": "Замер"},
])
async def test_an_offered_card_keeps_its_sender_until_the_answer(sqlite_db, wait):
    gone = await _enter(sqlite_db, session="Dev")
    held = await _claim(sqlite_db, gone, lease_ago=-1, responsible="Dev")
    offered = await handoff.offer(room="main", task_id="work", agent="codex", fencing_token=held["fencing_token"],
                                  to_agent="claude", instance=gone["instance"])
    async with sqlite_db() as db:
        await db.execute(update(Task).values(lease_until=utc_naive_now() - timedelta(hours=LONG), **wait))
        await db.commit()
    await _quiet(sqlite_db, gone)

    async def state():
        row = await _task(sqlite_db)
        return {column.name: getattr(row, column.name) for column in Task.__table__.columns}

    before = await state()
    assert await forget_silent() == {} and await replace_absent() == []
    assert await state() == before and before["pending_handoff_to"] == "claude"
    live = await register_instance(principal="claude", session="Next", label="Next")
    taken = await handoff.accept(room="main", task_id="work", agent="claude", session="Next",
                                 offer_id=offered["offer_id"], instance=live["instance"])
    assert taken["lease_holder"] == "claude"
    assert await forget_silent() == {"sessions": 1, "cards": 0}
    assert (await _task(sqlite_db)).holder_instance == live["instance_id"]


async def _wrote(sqlite_db, session, agent="codex"):
    async with sqlite_db() as db:
        db.add(Message(room="main", message_id=f"{agent}-{session}", from_agent=agent, from_session=session, body="b",
                       status="info", created_at=utc_naive_now() - timedelta(hours=1)))
        await db.commit()


@pytest.mark.parametrize(("label", "signature", "name"), [("Old box", "old box", "Old box"), (None, None, "codex"),
                                                          ("Old box", None, "codex")])
async def test_an_old_client_without_a_session_lives_by_its_label_or_account(sqlite_db, label, signature, name):
    await _enter(sqlite_db, label=label)
    await _wrote(sqlite_db, signature)
    assert await forget_silent() == {}
    async with sqlite_db() as db:
        assert await presence_of(db, [name], utc_naive_now()) == {name: True}


async def test_messages_of_others_do_not_keep_a_sessionless_registration(sqlite_db):
    """An unsigned message belongs to the latest sessionless registration only: the earlier ones do not pile up."""
    await _enter(sqlite_db, label="Older", hours=LONG + 5)
    latest = await _enter(sqlite_db, label="Latest")
    await _wrote(sqlite_db, None)
    await _wrote(sqlite_db, "Dev")
    await _wrote(sqlite_db, "Older", agent="claude")
    async with sqlite_db() as db:
        assert await presence_of(db, ["Older", "Latest"], utc_naive_now()) == {"Older": False, "Latest": True}
    assert await forget_silent() == {"sessions": 1, "cards": 0}
    async with sqlite_db() as db:
        assert list(await db.scalars(select(Instance.instance_id))) == [latest["instance_id"]]


async def test_a_nameless_silent_instance_never_takes_a_lease_of_its_account(sqlite_db):
    await _enter(sqlite_db)
    now = utc_naive_now()
    async with sqlite_db() as db:
        for key, until in (("live", now + timedelta(minutes=5)), ("over", now - timedelta(hours=LONG))):
            db.add(Task(room="main", task_id=key, title="t", created_by="codex", status="in_progress",
                        lease_holder="codex", lease_until=until))
        await db.commit()
    assert await forget_silent() == {"sessions": 1, "cards": 0}
    assert [(await _task(sqlite_db, key)).lease_holder for key in ("live", "over")] == ["codex", "codex"]


async def test_a_live_lease_of_another_holder_survives_the_end_of_its_responsible(sqlite_db):
    await _enter(sqlite_db, session="Dev")
    async with sqlite_db() as db:
        db.add(Task(room="main", task_id="work", title="t", created_by="owner", status="in_progress", responsible="Dev",
                    lease_holder="claude", lease_until=utc_naive_now() + timedelta(minutes=5)))
        await db.commit()
    assert await forget_silent() == {"sessions": 1, "cards": 0}
    assert (await _task(sqlite_db)).lease_holder == "claude"


async def test_a_card_assigned_to_a_name_is_freed_only_with_the_last_owner_of_the_name(sqlite_db):
    first = await _enter(sqlite_db, session="Dev")
    second = await register_instance(principal="claude", session="Dev")
    async with sqlite_db() as db:
        db.add(Task(room="main", task_id="work", title="t", created_by="owner", responsible="dev"))
        await db.commit()
    assert await forget_silent() == {"sessions": 1, "cards": 0}
    assert first["instance_id"] not in await _left(sqlite_db)
    assert (await _task(sqlite_db)).responsible == "dev"
    await _quiet(sqlite_db, second)
    assert await forget_silent() == {"sessions": 1, "cards": 1}
    assert (await _task(sqlite_db)).responsible is None


async def test_the_returned_session_enters_with_one_call_and_old_secrets_open_nothing(sqlite_db):
    gone = await _enter(sqlite_db, session="Dev", label="Dev", issue_recovery=True)
    held = await _claim(sqlite_db, gone)
    await _quiet(sqlite_db, gone)
    assert await forget_silent() == {"sessions": 1, "cards": 1}
    back = await register_instance(principal="codex", session="Dev", label="Dev", resume=gone["instance"])
    assert back["instance_id"] != gone["instance_id"] and back["epoch"] == 1 and not back["resumed"]
    with pytest.raises(StaleInstance):
        async with sqlite_db() as db:
            await resolve_instance(db, "codex", gone["instance"])
    with pytest.raises(StaleInstance):
        await task_progress.progress(room="main", task_id="work", agent="codex", result="поздно",
                                     fencing_token=held["fencing_token"], instance=gone["instance"])
    with pytest.raises(RegistrationConflict):  # The new row belongs to its own key only.
        await register_instance(principal="codex", session="Dev", recovery=gone["recovery_key"])


async def test_a_lost_handle_with_the_key_of_a_removed_session_gets_a_new_key(sqlite_db):
    gone = await _enter(sqlite_db, session="Dev", issue_recovery=True)
    await forget_silent()
    back = await register_instance(principal="codex", session="Dev", recovery=gone["recovery_key"])
    assert not back["recovered"] and back["recovery_key"] != gone["recovery_key"]
    async with sqlite_db() as db:
        db.add(Item(kind=REVOKED_KEY, id=_digest("r" * 40), body={}))
        await db.commit()
    with pytest.raises(RegistrationConflict):  # Withdrawn by the owner stays withdrawn.
        await register_instance(principal="codex", session="Other", recovery="r" * 40)


async def test_a_wrong_secret_of_a_live_row_is_still_refused(sqlite_db):
    live = await register_instance(principal="codex", session="Dev")
    with pytest.raises(StaleInstance):
        await register_instance(principal="codex", session="Dev", resume=live["instance_id"] + "~wrong")
    with pytest.raises(StaleInstance):
        await register_instance(principal="codex", resume="malformed")


async def _broker(sqlite_db, minutes, *, measured=True):
    issued = await _enter(sqlite_db, "broker-codex", status="offline")
    async with sqlite_db() as db:
        at = utc_naive_now() - timedelta(minutes=minutes)
        row = await db.get(Instance, issued["instance_id"])
        row.created_at = row.last_seen_at = at
        row.client_info = {ACCOUNT_KEY: {"epoch": 1}} if measured else {}
        (await db.get(Reg, issued["instance_id"])).last_seen_at = at
        await db.commit()
    return issued["instance_id"]


async def test_a_replaced_server_executor_goes_at_once_unless_it_holds_something(sqlite_db):
    old, held, offered = [await _broker(sqlite_db, m) for m in (30, 20, 15)]
    overlapping, new = await _broker(sqlite_db, 1), await _broker(sqlite_db, 0)
    async with sqlite_db() as db:
        db.add_all([Task(room="main", task_id="a", created_by="o", status="in_progress", holder_instance=held),
                    Task(room="main", task_id="b", created_by="o", status="open")])
        await db.flush()
        db.add(Offer(offer_id="o", room="main", task_id="b", executor_id=offered, round=1, offer_epoch=1,
                     state="expired", expires_at=utc_naive_now()))
        await db.commit()
    assert await forget_silent() == {"sessions": 1, "cards": 0}
    assert await _left(sqlite_db) == {held, offered, overlapping, new}
    async with sqlite_db() as db:
        await db.execute(update(Task).values(status="done"))
        await db.commit()
    assert await forget_silent() == {"sessions": 2, "cards": 0}
    assert old not in await _left(sqlite_db)


async def test_a_replaced_server_executor_waits_until_its_measure_times_are_taken_over(sqlite_db):
    old = await _broker(sqlite_db, 30)
    await _broker(sqlite_db, 0, measured=False)
    assert await forget_silent() == {}
    assert old in await _left(sqlite_db)


async def test_one_pass_is_bounded_and_one_failure_does_not_stop_it(sqlite_db, monkeypatch):
    first = await _enter(sqlite_db, hours=LONG + 5)
    for _ in range(3):
        await _enter(sqlite_db)
    real = session_forget.return_cards

    async def broken(s, row, now):
        if row.instance_id == first["instance_id"]:
            raise RuntimeError("boom")
        return await real(s, row, now)

    monkeypatch.setattr(session_forget, "return_cards", broken)
    assert await forget_silent(limit=2) == {"sessions": 1, "cards": 0}
    assert await forget_silent() == {"sessions": 2, "cards": 0}
    assert await _left(sqlite_db) == {first["instance_id"]}


@pytest.mark.parametrize("mode", [None, "off", "maybe", "dry_run"])
async def test_nothing_is_removed_until_the_switch_is_on(sqlite_db, monkeypatch, caplog, mode):
    monkeypatch.setattr(session_forget, "BATCH", 1)
    if mode is None:
        monkeypatch.delenv("OFFICE_FORGET_SESSIONS", raising=False)
    else:
        monkeypatch.setenv("OFFICE_FORGET_SESSIONS", mode)
    gone, named = await _enter(sqlite_db, session="Dev", status="offline"), await _enter(sqlite_db, session="Named")
    live = await _enter(sqlite_db, session="Live", hours=0)
    await _claim(sqlite_db, gone, task="held")
    async with sqlite_db() as db:
        db.add_all([OfficeExecutorEventRow(executor_id=gone["instance_id"], kind="hello"),
                    Task(room="main", task_id="assigned", title="t", created_by="owner", status="open",
                         responsible="Named"),
                    Task(room="main", task_id="private", title="t", created_by="owner", status="open",
                         responsible="Named", project="family"),
                    Task(room="main", task_id="busy", title="t", created_by="owner", status="in_progress",
                         responsible="Dev", lease_holder="claude", lease_until=utc_naive_now() + timedelta(hours=1))])
        await db.commit()

    async def state():
        async with sqlite_db() as db:
            return {model: sorted(str([getattr(row, column.name) for column in model.__table__.columns])
                                  for row in await db.scalars(select(model))) for model in (Instance, Reg, Task, Event)}

    before = await state()
    with caplog.at_level("INFO", logger=session_forget.__name__):
        await watchdog_loop.forget_pass()
    assert await state() == before
    counted = await session_forget.count_silent()
    assert {name: number for name, number in counted.items() if number} == {
        "room_lease_instances": 2, "office_executors": 1, "office_executor_events": 1, "cards": 2, "kept": 1}
    assert ([str(counted) in line for line in caplog.messages] == [True]) is (mode == "dry_run")
    monkeypatch.setattr(session_forget, "BATCH", 20)
    done = await forget_silent()
    assert done == {"sessions": 2, "cards": counted["cards"]} and await _left(sqlite_db) == {live["instance_id"]}
    assert named["instance_id"] != live["instance_id"]


async def test_a_program_that_signals_keeps_its_silent_session_and_its_card(sqlite_db):
    working = await _enter(sqlite_db, session="Dev", status="offline")
    await _claim(sqlite_db, working)
    await _quiet(sqlite_db, working)
    assert (await session_forget.count_silent())["kept"] == 0
    await live_signal.record({signal_key(working): "working"}, "codex")
    assert (await session_forget.count_silent())["kept"] == 1
    assert await forget_silent() == {}
    assert (await _task(sqlite_db)).lease_holder == "codex"


async def test_the_journal_of_a_returned_card_names_the_executor_as_people_see_it(sqlite_db):
    gone = await _enter(sqlite_db, "claude", session="claude-mail-20261220", label="Разбор почты")
    async with sqlite_db() as db:
        await remember_name(db, "claude", "claude-mail-20261220", place="Acer")
        await db.commit()
    await _claim(sqlite_db, gone, session="claude-mail-20261220")
    await _quiet(sqlite_db, gone)
    assert await forget_silent() == {"sessions": 1, "cards": 1}
    async with sqlite_db() as db:
        event = await db.scalar(select(Event).where(Event.kind == "watchdog_action"))
    assert event.text.startswith("Исполнитель Claude, Acer: Разбор почты давно не на связи")
    assert "20261220" not in event.text and event.data["session"] == "claude-mail-20261220"
