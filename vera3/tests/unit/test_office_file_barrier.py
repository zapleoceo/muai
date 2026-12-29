"""One barrier of files for every way a card gets a holder. The races are in the PostgreSQL test."""
from __future__ import annotations

import ast
import logging
import re
import unicodedata
from datetime import timedelta
from pathlib import Path

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import (
    accept_offer,
    offered,
    open_task,
    ready_executor,
    set_policy,
)
from sqlalchemy import select, update
from test_office_broker_executor import _ready, env  # noqa: F401
from test_office_self_pickup import _card, _join, _next
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import (
    batch_quota,
    file_barrier,
    fitness,
    pm_access,
    quota_order,
)
from vera_shared.office.files_in_work import files_busy
from vera_shared.office.ports.executor import OfferLost
from vera_shared.office.waiting_cards import FILES_BUSY, waiting_cards
from vera_shared.room import (
    handoff,
    privacy,
    task_progress,
    task_queue,
    tasks,
    visit,
    watchdog,
)
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.tasks import TaskBusy
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SHARED = Path(file_barrier.__file__).resolve().parents[1]
FILES = {"paths": ["src/a.py"]}


@pytest.fixture(autouse=True)
def coder(monkeypatch):
    async def _fits(*_args):
        return fitness.Needs()

    async def _opens(gate, *_args):  # the subscription is not the subject here, and some callers have no instance
        gate.left = batch_quota.Left(9, "reserve")
        return True

    async def _allowed(*_args, **_fields):
        return quota_order.Verdict()

    monkeypatch.setattr(batch_quota.Gate, "opens", _opens)
    monkeypatch.setattr(quota_order, "named_card", _allowed)
    monkeypatch.setattr(fitness, "withheld", _fits)
    monkeypatch.setenv("OFFICE_PM_BATCHES", "on")


async def _add(db, *cards):
    async with db() as s:
        s.add_all(cards)


async def _claim(key, agent="claude", **fields):
    return await tasks.claim(room="main", task_id=key, agent=agent, lease_seconds=600, **fields)


async def _row(db, key):
    async with db() as s:
        return await s.get(RoomTaskRow, ("main", key))


async def _set(db, key, **values):
    async with db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == key).values(**values))


async def _busy(db, key):
    """What the queue and a server executor are told: they still pass over such a card."""
    async with db() as s:
        return await file_barrier.refusal(s, await s.get(RoomTaskRow, ("main", key)),
                                          file_barrier.Taker("broker-claude"), via="next")


async def _notes(db, key):
    async with db() as s:
        return [event.text for event in await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == key, RoomTaskEventRow.kind == "watchdog_action").order_by(RoomTaskEventRow.id))
            if event.data["action"] == file_barrier.SHARED]


async def _visit(instance):
    return await visit.visit_work(room="main", agent="dot", instance=instance, project=None, lease_seconds=60,
                                  session=None, account=None)


@pytest.mark.parametrize("end", ["released", "done", "expired", "handed over"])
async def test_an_urgent_card_waits_for_a_live_less_urgent_one(sqlite_db, end) -> None:
    await _add(sqlite_db, _card("p2", priority=2, **FILES))
    held = await _claim("p2")
    await _add(sqlite_db, _card("p0", priority=0, paths=["src"]))
    dot = await _join("Two")
    answer = await _visit(dot)
    assert answer["action"] == "wait" and "срочная p0 ждёт p2" in answer["reason"]
    assert "сейчас меняет карточка p2" in await _busy(sqlite_db, "p0")
    assert (await _row(sqlite_db, "p0")).fencing_token == 0

    if end == "expired":
        await _set(sqlite_db, "p2", lease_until=utc_naive_now() - timedelta(seconds=1), status="blocked")
    elif end == "handed over":
        await handoff.offer(room="main", task_id="p2", agent="claude", fencing_token=1, to_agent="dot")
        assert (await _visit(dot))["action"] == "wait"  # an offer alone changes nothing
        await handoff.accept(room="main", task_id="p2", agent="dot", instance=dot)
    else:
        await tasks.release(room="main", task_id="p2", agent="claude", fencing_token=held["fencing_token"],
                            status="open" if end == "released" else "done")
    assert await _next(instance=dot) == "p0"


async def test_handing_over_to_a_third_executor_keeps_the_urgent_card_waiting(sqlite_db) -> None:
    await _add(sqlite_db, _card("p2", **FILES), _card("p0", priority=0, **FILES))
    await _set(
        sqlite_db, "p2", status="in_progress", lease_holder="claude", fencing_token=1,
        lease_until=utc_naive_now() + timedelta(hours=1))
    await handoff.offer(room="main", task_id="p2", agent="claude", fencing_token=1, to_agent="codex")
    await handoff.accept(room="main", task_id="p2", agent="codex")
    assert await _next(instance=await _join("Two")) is None


async def test_the_owner_hears_about_an_urgent_card_that_waits(sqlite_db) -> None:
    await _add(sqlite_db, _card("p2", **FILES))
    await _claim("p2")
    await _add(sqlite_db, _card("p0", priority=0, **FILES), _card("p1", priority=1, **FILES))
    async with sqlite_db() as s:
        found, _ = await waiting_cards(s, "main", utc_naive_now())
    assert [(card.task_id, card.reason) for card in found] == [("p0", FILES_BUSY)]


# every way to a holder: how the second card is taken by somebody else

async def _by_claim(_db, key):
    await _claim(key, "codex")


async def _by_handoff(db, key):
    await _set(db, key, status="in_progress", lease_holder="gemini", fencing_token=1,
               lease_until=utc_naive_now() + timedelta(hours=1))
    await handoff.offer(room="main", task_id=key, agent="gemini", fencing_token=1, to_agent="codex")
    await handoff.accept(room="main", task_id=key, agent="codex")


async def _by_next(_db, _key):
    await _next("codex")


async def _by_relay(_db, _key):
    await task_queue.next_task(room="main", agent="vera", project=None, lease_seconds=60, session=None,
                               account=None, relay=True)


WAYS = {"claim": _by_claim, "handoff": _by_handoff, "next": _by_next, "relay": _by_relay}
REFUSED = {"claim": TaskBusy, "handoff": handoff.HandoffError}


async def _try(way, db, key="second"):
    try:
        await WAYS[way](db, key)
    except (TaskBusy, handoff.HandoffError) as exc:
        assert type(exc) is REFUSED[way]
        return str(exc)
    return None


@pytest.mark.parametrize("way", WAYS)
async def test_a_busy_file_is_a_note_for_who_names_the_card_and_stops_the_queue(sqlite_db, way) -> None:
    await _add(sqlite_db, _card("first", **FILES))
    await _claim("first")
    await _add(sqlite_db, _card("second", paths=["src"]))
    assert await _try(way, sqlite_db) is None
    notes, named = await _notes(sqlite_db, "second"), way in REFUSED
    assert (await _row(sqlite_db, "second")).lease_holder == ("codex" if named else None)
    assert notes == (["Те же файлы сейчас меняет карточка first. Согласуйте правки с её исполнителем."] if named else [])
    if not named:
        await _set(sqlite_db, "second", paths=["docs"])
        assert await _try(way, sqlite_db) is None
        assert (await _row(sqlite_db, "second")).lease_holder == ("vera" if way == "relay" else "codex")


async def test_the_holder_reads_the_note_in_the_answer(sqlite_db) -> None:
    await _add(sqlite_db, _card("first", **FILES), _card("second", **FILES), _card("third", paths=["docs"]))
    assert "Те же файлы" not in (await _claim("first")).get("warning", "")
    assert "Те же файлы сейчас меняет карточка first" in (await _claim("second", "codex"))["warning"]
    assert "Те же файлы" not in (await _claim("third", "gemini")).get("warning", "")


@pytest.mark.parametrize("way", WAYS)
async def test_off_never_looks_and_shadow_only_records(sqlite_db, monkeypatch, caplog, way) -> None:
    monkeypatch.setenv("OFFICE_PM_BATCHES", "shadow")
    await _add(sqlite_db, _card("first", **FILES))
    await _claim("first")
    await _add(sqlite_db, _card("second", **FILES), _card("third", project="vera", **FILES))
    with caplog.at_level(logging.INFO, logger=file_barrier.__name__):
        assert await _try(way, sqlite_db) is None
    assert (await _row(sqlite_db, "second")).lease_holder == ("vera" if way == "relay" else "codex")
    via = way if way in REFUSED else "next"
    assert f"file barrier would refuse: via={via} card=second holder=first" in caplog.text

    looks = []  # an error would be swallowed like any failed look, so the calls are counted

    async def _count(*args, **_kwargs):
        looks.append(args)
        return []

    monkeypatch.setenv("OFFICE_PM_BATCHES", "off")
    monkeypatch.setattr(file_barrier, "in_work", _count)
    assert await _try(way, sqlite_db, "third") is None
    assert (await _row(sqlite_db, "third")).lease_holder == ("vera" if way == "relay" else "codex")
    assert not looks


async def test_a_failed_shadow_look_costs_nothing(sqlite_db, monkeypatch, caplog) -> None:
    async def _broken(*_args):
        raise RuntimeError("secret")

    monkeypatch.setenv("OFFICE_PM_BATCHES", "shadow")
    monkeypatch.setattr(file_barrier, "in_work", _broken)
    await _add(sqlite_db, _card("first", **FILES))
    assert (await _claim("first", title="new"))["title"] == "new"
    assert "file barrier failed: RuntimeError" in caplog.text and "secret" not in caplog.text


async def _offer_case(db, monkeypatch, mode):
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    handle = await ready_executor(max_parallel=2)
    await set_policy(db, ["claude"])
    await open_task(db, "second")
    await _set(db, "second", **FILES)
    offer = await offered(db, "second")
    await _add(db, _card("first", project="Office", **FILES))
    await _claim("first", "codex")
    return handle, offer


async def test_an_offer_is_accepted_only_when_the_files_are_free(sqlite_db, monkeypatch) -> None:
    async def _plenty(*_args):
        return batch_quota.Left(9, "reserve")

    monkeypatch.setattr(batch_quota, "cards_left", _plenty)
    handle, offer = await _offer_case(sqlite_db, monkeypatch, "on")
    with pytest.raises(OfferLost, match="карточка first"):
        await accept_offer(handle, offer)
    assert (await _row(sqlite_db, "second")).status == "open"
    async with sqlite_db() as s:  # and a retry is not spent on it
        assert await files_busy(s, await s.get(RoomTaskRow, ("main", "second")), utc_naive_now())
    await tasks.release(room="main", task_id="first", agent="codex", fencing_token=1, status="done")
    first = await accept_offer(handle, offer)
    assert first.task_id == "second" and await accept_offer(handle, offer) == first


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_an_offer_is_accepted_as_before(sqlite_db, monkeypatch, mode) -> None:
    handle, offer = await _offer_case(sqlite_db, monkeypatch, mode)
    assert (await accept_offer(handle, offer)).task_id == "second"


async def test_a_server_executor_cannot_accept_two_cards_with_the_same_files(sqlite_db) -> None:
    broker, person = file_barrier.Taker("broker-claude", "li_1"), file_barrier.Taker("claude", "li_1")
    await _add(sqlite_db, *(_card(f"{name}-held", project=name, status="in_progress", lease_holder=who.agent,
                                  holder_instance="li_1", lease_until=utc_naive_now() + timedelta(hours=1), **FILES)
                            for name, who in (("one", broker), ("two", person))),
               _card("a", project="one", **FILES), _card("b", project="two", **FILES))
    async with sqlite_db() as s:
        assert await file_barrier.refusal(s, await s.get(RoomTaskRow, ("main", "a")), broker, via="offer")
        assert not await file_barrier.refusal(s, await s.get(RoomTaskRow, ("main", "b")), person, via="offer")


async def test_the_server_pickup_waits_too(sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "office")
    ex = await _ready(sqlite_db, FakeBroker())
    await _add(sqlite_db, _card("first", project="Office", **FILES))
    await _claim("first", "codex")
    await open_task(sqlite_db, "second")
    await _set(sqlite_db, "second", priority=0, **FILES)
    await ex._pick()
    assert (await _row(sqlite_db, "second")).status == "open"


async def _two_writers(db):
    """A state from the time before the switch: two live cards with the same files."""
    live = {"status": "in_progress", "lease_until": utc_naive_now() + timedelta(hours=1), "fencing_token": 1, **FILES}
    one = await register_instance(principal="dot", label="One", session="One")
    await _add(db, _card("mine", lease_holder="dot", holder_instance=one["instance_id"], holder_epoch=1, **live),
               _card("theirs", lease_holder="claude", **live))
    return one["instance"]


async def test_a_live_lease_of_the_caller_is_never_refused(sqlite_db) -> None:
    one = await _two_writers(sqlite_db)
    assert (await _claim("mine", "dot", instance=one))["fencing_token"] == 1
    assert (await _claim("mine", "dot", instance=one, paths=["src/a.py"]))["fencing_token"] == 1
    await tasks.update(room="main", task_id="mine", agent="dot", fencing_token=1, instance=one, extend_seconds=900)
    resumed = (await register_instance(principal="dot", resume=one))["instance"]
    assert (await _claim("mine", "dot", instance=resumed))["fencing_token"] == 2
    other = await _join("Two")
    with pytest.raises(TaskBusy, match="another instance"):
        await _claim("mine", "dot", instance=other)
    assert (await _claim("mine", "dot", instance=other, takeover=True))["fencing_token"] == 3


async def test_the_card_that_holds_the_files_can_be_handed_over(sqlite_db) -> None:
    await _add(sqlite_db, _card("first", **FILES))
    await _claim("first")
    await handoff.offer(room="main", task_id="first", agent="claude", fencing_token=1, to_agent="codex")
    assert (await handoff.accept(room="main", task_id="first", agent="codex"))["lease_holder"] == "codex"


async def test_an_own_card_is_resumed_after_its_lease_even_if_the_files_were_taken(sqlite_db) -> None:
    late = {"status": "blocked", "lease_holder": "claude", "lease_until": utc_naive_now() - timedelta(minutes=1)}
    await _add(sqlite_db, _card("first", **FILES, **late))
    assert (await _claim("first"))["fencing_token"] == 1
    await _set(sqlite_db, "first", **late)
    await _add(sqlite_db, _card("second", **FILES))
    await _claim("second", "codex")
    assert "карточка second" in (await _claim("first"))["warning"]


async def test_one_session_leads_its_cards_in_turn_but_an_unnamed_one_is_nobody(sqlite_db) -> None:
    await _add(sqlite_db, *(_card(key, **FILES) for key in ("a", "b", "c", "d")))
    await _claim("a", session="S1")
    await _claim("b", session="S1")
    assert not await _notes(sqlite_db, "b")
    for key, session in (("c", "S2"), ("d", None)):
        assert "Те же файлы" in (await _claim(key, session=session))["warning"]


async def test_a_holder_adds_busy_files_or_moves_onto_them_with_a_note(sqlite_db) -> None:
    await _add(sqlite_db, _card("first", **FILES), _card("second", paths=["docs"]))
    await _claim("first")
    await _claim("second", "codex")
    assert (await _claim("second", "codex", paths=["docs", "lib"]))["paths"] == ["docs", "lib"]
    assert not await _notes(sqlite_db, "second")
    assert "карточка first" in (await _claim("second", "codex", paths=["docs", "src"]))["warning"]
    await tasks.release(room="main", task_id="second", agent="codex", fencing_token=1, status="done")
    await _claim("fresh", "gemini", title="New", paths=["src/a.py"])  # no project yet: nothing to compare with
    assert not await _notes(sqlite_db, "fresh")
    moved = await tasks.update(room="main", task_id="fresh", agent="gemini", fencing_token=1, project="muai")
    (note,) = await _notes(sqlite_db, "fresh")
    assert moved["project"] == "muai" and "карточка first" in note


async def test_an_empty_list_does_not_hide_the_files_of_a_card(sqlite_db) -> None:
    await _add(sqlite_db, _card("first", **FILES), _card("second", **FILES))
    await _claim("first")
    assert "карточка first" in (await _claim("second", "codex", paths=[]))["warning"]


@pytest.mark.parametrize("agent", ["dot", "broker-claude"])
async def test_no_event_of_a_public_card_names_a_personal_holder(sqlite_db, monkeypatch, agent) -> None:
    async def _allowed(*_args):
        return False

    async def _warning(*_args):
        return "общее предупреждение"

    monkeypatch.setattr(pm_access, "server_barred", _allowed)
    monkeypatch.setattr(fitness, "claim_warning", _warning)
    await _add(sqlite_db, _card("secret-7", personal=True, **FILES), _card("open-card", **FILES))
    await _set(sqlite_db, "secret-7", status="in_progress", lease_holder="claude-duet",
               lease_until=utc_naive_now() + timedelta(hours=1))
    with privacy.reading_as(True):
        if agent == "dot":
            told = (await _claim("open-card", agent))["warning"]
            assert "secret-7" in told and "общее предупреждение" in told
        else:
            with pytest.raises(TaskBusy, match="другая карточка"):
                await _claim("open-card", agent)
    async with sqlite_db() as s:
        events = (await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "open-card"))).all()
    assert events and not any("secret-7" in f"{event.text} {event.data}" for event in events)
    if agent == "dot":
        (claimed,) = (event for event in events if event.kind == "claimed")
        assert claimed.data["warning"] == "общее предупреждение"
        (note,) = await _notes(sqlite_db, "open-card")
        assert "другая карточка" in note


@pytest.mark.parametrize(("reads", "agent", "named"), [(True, "codex", True), (False, "codex", False),
                                                       (True, "broker-claude", False)])
async def test_a_personal_holder_is_named_only_to_its_readers(sqlite_db, caplog, reads, agent, named) -> None:
    await _add(sqlite_db, _card("secret-7", personal=True, **FILES), _card("open-card", **FILES))
    await _set(sqlite_db, "secret-7", status="in_progress", lease_holder="claude-duet",
               lease_until=utc_naive_now() + timedelta(hours=1))
    with privacy.reading_as(reads), caplog.at_level(logging.INFO, logger=file_barrier.__name__):
        async with sqlite_db() as s:
            reason = await file_barrier.refusal(s, await s.get(RoomTaskRow, ("main", "open-card")),
                                                file_barrier.Taker(agent), via="next")
        answer = await _visit(await _join("Two"))
    assert ("secret-7" in reason) == named and "сейчас меняет" in reason
    assert ("secret-7" in answer["reason"]) == reads
    assert "card=open-card holder=hidden" in caplog.text and "secret-7" not in caplog.text


@pytest.mark.parametrize("mode", ["shadow", "on"])
async def test_unknown_files_are_marked_and_not_refused(sqlite_db, monkeypatch, caplog, mode) -> None:
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    await _add(sqlite_db, _card("blank"), _card("first", **FILES), _card("second", **FILES))
    with caplog.at_level(logging.INFO, logger=file_barrier.__name__):
        await _claim("blank")
        assert "file barrier unknown: via=claim card=blank files=unknown in_work_without_files=0" in caplog.text
        await _claim("first", "codex")
        assert "file barrier unknown: via=claim card=first files=named in_work_without_files=1" in caplog.text
    if mode == "on":
        assert "Ещё у 1 карточек в работе файлы не указаны" in await _busy(sqlite_db, "second")


async def test_cards_without_files_go_one_after_another_in_their_project(sqlite_db) -> None:
    await _add(sqlite_db, _card("blank"), _card("blank2"), _card("named", **FILES), _card("far", project="vera"),
               _card("own", personal=True))
    await _claim("blank")
    assert "не указаны файлы, а карточка blank " in await _busy(sqlite_db, "blank2")
    for free in ("named", "far", "own"):  # files are named, another project, no common pickup
        assert await _claim(free, "claude-duet")
    assert "Назовите файлы в paths" in (await _claim("blank2", "codex"))["warning"]
    assert (await _claim("blank2", "codex", paths=["lib/x.py"]))["lease_holder"] == "codex"
    assert (await _claim("blank"))["lease_holder"]  # a renewal is never refused


async def _park(db, key, agent="claude"):
    from vera_shared.room.task_wait import wait

    await wait(room="main", task_id=key, agent=agent, until_seconds=600, reason="ждёт ответа",
               fencing_token=(await _row(db, key)).fencing_token)


async def _report(db, key, agent):
    return await tasks.update(room="main", task_id=key, agent=agent, note="готов шаг",
                              fencing_token=(await _row(db, key)).fencing_token)


@pytest.mark.parametrize("fields", [{}, FILES])
@pytest.mark.parametrize("resume", ["report", "progress", "renewal", "longer wait", "time"])
async def test_a_waiting_card_is_still_in_work(sqlite_db, fields, resume) -> None:
    """The holder may go on before the time it named, and the server learns of an edit only after it.
    So the queue gives nobody a card of the same files, before the return and after it."""
    from vera_shared.room.task_progress import progress

    await _add(sqlite_db, *(_card(key, **fields) for key in "abc"))
    await _claim("a")
    await _park(sqlite_db, "a")
    two = await _join("Two")
    refused = "сейчас меняет карточка a" if fields else "не указаны файлы, а карточка a"
    assert (await _visit(two))["action"] == "wait"
    assert refused in await _busy(sqlite_db, "b")
    if resume == "report":
        await _report(sqlite_db, "a", "claude")
    elif resume == "progress":
        await progress(room="main", task_id="a", agent="claude", fencing_token=1, result="готов шаг")
        assert (await _row(sqlite_db, "a")).waiting_until is None
    elif resume == "renewal":
        assert (await _claim("a"))["fencing_token"] == 1
    elif resume == "longer wait":
        await _park(sqlite_db, "a")
    else:
        await _set(sqlite_db, "a", waiting_until=utc_naive_now() - timedelta(seconds=1))
    assert (await _visit(two))["action"] == "wait"
    assert refused in await _busy(sqlite_db, "c")
    await tasks.release(room="main", task_id="a", agent="claude", status="done", note="готово", fencing_token=1)
    assert (await _claim("b", "codex"))["lease_holder"] == "codex"


async def test_the_queue_passes_over_a_second_card_without_files(sqlite_db) -> None:
    await _add(sqlite_db, _card("p2", priority=2))
    assert (await _visit(await _join("One")))["task"]["task_id"] == "p2"
    await _add(sqlite_db, _card("p0", priority=0), _card("named", priority=3, **FILES))
    assert (await _visit(await _join("Two")))["task"]["task_id"] == "named"
    assert "срочная p0 ждёт p2" in (await _visit(await _join("Three")))["reason"]


async def test_a_server_executor_is_refused_and_the_card_stays_as_it_was(sqlite_db, monkeypatch) -> None:
    async def _allowed(*_args):
        return False

    monkeypatch.setattr(pm_access, "server_barred", _allowed)
    await _add(sqlite_db, _card("first", **FILES), _card("second", **FILES))
    await _claim("first")
    with pytest.raises(TaskBusy):
        await _claim("second", "broker-claude", title="changed")
    async with sqlite_db() as s:
        (event,) = (await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "second"))).all()
    assert event.data["action"] == "claim_refused" and "files_busy" in event.text
    row = await _row(sqlite_db, "second")
    assert row.title is None and row.lease_holder is None


@pytest.mark.parametrize("freed", [True, False])
@pytest.mark.parametrize("write", ["update", "progress", "claim"])
async def test_a_late_holder_goes_on_over_busy_files_with_a_note(sqlite_db, write, freed) -> None:
    await _add(sqlite_db, _card("first", **FILES), _card("second", **FILES))
    await _claim("first")
    await _set(sqlite_db, "first", lease_until=utc_naive_now() - timedelta(minutes=1))
    if freed:
        await watchdog.check_task("main", "first", utc_naive_now() + timedelta(hours=9))
        assert (await _row(sqlite_db, "first")).status == "open"
    await _claim("second", "codex")
    held = {"room": "main", "task_id": "first", "agent": "claude", "fencing_token": 1}
    await {"update": lambda: tasks.update(**held, note="итог"),
           "progress": lambda: task_progress.progress(**held, result="итог"),
           "claim": lambda: _claim("first")}[write]()
    row = await _row(sqlite_db, "first")
    assert row.lease_holder == "claude" and row.lease_until > utc_naive_now()
    (note,) = await _notes(sqlite_db, "first")
    assert "карточка second" in note
    assert (await _row(sqlite_db, "second")).lease_holder == "codex"


@pytest.mark.parametrize("status", ["open", "done", "blocked"])
async def test_a_late_holder_returns_or_closes_the_card_without_a_note(sqlite_db, status) -> None:
    await _add(sqlite_db, _card("first", **FILES), _card("second", **FILES))
    await _claim("first")
    await _set(sqlite_db, "first", lease_until=utc_naive_now() - timedelta(minutes=1))
    await _claim("second", "codex")
    row = await tasks.release(room="main", task_id="first", agent="claude", fencing_token=1, status=status, note="итог")
    assert (row["status"], row["lease_holder"], row["note"]) == (status, None, "итог")
    assert not await _notes(sqlite_db, "first")


async def test_no_code_writes_a_holder_past_the_barrier() -> None:
    """A new path to a lease must call the barrier: both `enter` and the check, in the same function.
    A function inside a function runs in the transaction of the outer one, so it is judged with it."""
    checks, givers = {"refusal", "verdict", "allows"}, {"apply_claim", "give_lease", "resume_lease"}
    takes, enters = {}, set()
    root = SHARED.parents[1]
    for path in (*SHARED.rglob("*.py"), *root.glob("services/*/src/**/*.py")):
        for fn in _outer_functions(_judged(path.read_text(encoding="utf-8"))):
            calls = {node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                     for node in ast.walk(fn) if isinstance(node, ast.Call)}
            if "enter" in calls:
                enters.add(f"{path.stem}.{fn.name}")
            writes = any(
                isinstance(node, ast.Assign) and not (isinstance(node.value, ast.Constant) and node.value.value is None)
                and "lease_holder" in {target.attr for goal in node.targets for target in ast.walk(goal)
                                       if isinstance(target, ast.Attribute)}
                and not _clears(node) for node in ast.walk(fn))
            if givers & calls and fn.name != "apply_claim" or writes and fn.name not in givers:
                takes[f"{path.stem}.{fn.name}"] = "enter" in calls and bool(checks & calls)
    # the release lease changes no files, so `files_in_work.in_work` does not count it and it waits for nobody
    assert takes.pop("cards.lease") is False
    assert takes == dict.fromkeys(
        ("task_take.claim", "queue_picker.picker", "broker_pickup._take", "accept.office_accept",
         "handoff.accept", "late_renewal.regain", "broker_run_store.take_over"), True)
    assert "task_queue.next_task" in enters  # it leases through the picker and has to lock before it reads the visit


@pytest.mark.parametrize("write", ["row.lease_holder = name", "row.\uff4cease_holder = name", "apply_cl\uff41im(row)"])
async def test_a_holder_written_in_lookalike_letters_is_judged_too(write) -> None:
    """Python reads such letters as the plain ones."""
    fn, = _outer_functions(_judged(f"def take(row, name):\n    {write}\n"))
    assert {"lease_holder", "apply_claim"} & {getattr(node, "attr", getattr(node, "id", "")) for node in ast.walk(fn)}


def _judged(text: str) -> ast.Module:
    """The source without parsing it when it has none of the names that decide something in the test above."""
    named = re.search(r"\b(?:lease_holder|apply_claim|enter)\b", unicodedata.normalize("NFKC", text))
    return ast.parse(text if named else "")


def _outer_functions(node: ast.AST):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.AsyncFunctionDef | ast.FunctionDef):
            yield child
        else:
            yield from _outer_functions(child)


def _clears(node: ast.Assign) -> bool:
    """`row.status, row.lease_holder, row.lease_until = "open", None, None` ends a lease."""
    goal, value = node.targets[0], node.value
    if not (isinstance(goal, ast.Tuple) and isinstance(value, ast.Tuple)):
        return False
    return any(isinstance(left, ast.Attribute) and left.attr == "lease_holder"
               and isinstance(right, ast.Constant) and right.value is None
               for left, right in zip(goal.elts, value.elts, strict=True))
