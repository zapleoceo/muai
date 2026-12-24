"""One barrier of files for every way a card gets a holder. The races are in the PostgreSQL test."""
from __future__ import annotations

import ast
import logging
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
from vera_shared.office import file_barrier, fitness
from vera_shared.office.files_in_work import files_busy
from vera_shared.office.ports.executor import OfferLost
from vera_shared.office.waiting_cards import FILES_BUSY, waiting_cards
from vera_shared.room import handoff, privacy, task_queue, tasks, visit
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
    with pytest.raises(TaskBusy, match="сейчас меняет карточка p2"):
        await _claim("p0", "dot", instance=dot)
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
async def test_a_busy_file_refuses_and_a_free_one_does_not(sqlite_db, way) -> None:
    await _add(sqlite_db, _card("first", **FILES))
    await _claim("first")
    await _add(sqlite_db, _card("second", paths=["src"]))
    reason = await _try(way, sqlite_db)
    assert (await _row(sqlite_db, "second")).lease_holder == ("gemini" if way == "handoff" else None)
    assert way not in REFUSED or reason.startswith("files_busy: ") and "карточка first" in reason
    await _set(sqlite_db, "second", paths=["docs"])
    if way == "handoff":
        await handoff.accept(room="main", task_id="second", agent="codex")
    else:
        assert await _try(way, sqlite_db) is None
    assert (await _row(sqlite_db, "second")).lease_holder == ("vera" if way == "relay" else "codex")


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


async def test_an_own_card_is_resumed_after_its_lease_unless_the_files_were_taken(sqlite_db) -> None:
    late = {"status": "blocked", "lease_holder": "claude", "lease_until": utc_naive_now() - timedelta(minutes=1)}
    await _add(sqlite_db, _card("first", **FILES, **late))
    assert (await _claim("first"))["fencing_token"] == 1
    await _set(sqlite_db, "first", **late)
    await _add(sqlite_db, _card("second", **FILES))
    await _claim("second", "codex")
    with pytest.raises(TaskBusy, match="карточка second"):
        await _claim("first")


async def test_one_session_leads_its_cards_in_turn_but_an_unnamed_one_is_nobody(sqlite_db) -> None:
    await _add(sqlite_db, *(_card(key, **FILES) for key in ("a", "b", "c")))
    await _claim("a", session="S1")
    assert (await _claim("b", session="S1"))["lease_holder"] == "claude"
    for session in ("S2", None):
        with pytest.raises(TaskBusy, match="files_busy"):
            await _claim("c", session=session)


async def test_a_holder_cannot_add_busy_files_or_move_onto_them(sqlite_db) -> None:
    await _add(sqlite_db, _card("first", **FILES), _card("second", paths=["docs"]))
    await _claim("first")
    await _claim("second", "codex")
    with pytest.raises(TaskBusy, match="карточка first"):
        await _claim("second", "codex", paths=["docs", "src"])
    assert (await _claim("second", "codex", paths=["docs", "lib"]))["paths"] == ["docs", "lib"]
    await _claim("fresh", "gemini", title="New", paths=["src/a.py"])  # no project yet: nothing to compare with
    with pytest.raises(TaskBusy, match="карточка first"):
        await tasks.update(room="main", task_id="fresh", agent="gemini", fencing_token=1, project="muai")
    moved = await tasks.update(room="main", task_id="fresh", agent="gemini", fencing_token=1, project="vera")
    assert moved["project"] == "vera"


async def test_an_empty_list_does_not_hide_the_files_of_a_card(sqlite_db) -> None:
    await _add(sqlite_db, _card("first", **FILES), _card("second", **FILES))
    await _claim("first")
    with pytest.raises(TaskBusy, match="files_busy"):
        await _claim("second", "codex", paths=[])


@pytest.mark.parametrize(("reads", "agent", "named"), [(True, "codex", True), (False, "codex", False),
                                                       (True, "broker-claude", False)])
async def test_a_personal_holder_is_named_only_to_its_readers(sqlite_db, caplog, reads, agent, named) -> None:
    await _add(sqlite_db, _card("secret-7", personal=True, **FILES), _card("open-card", **FILES))
    await _set(sqlite_db, "secret-7", status="in_progress", lease_holder="claude-duet",
               lease_until=utc_naive_now() + timedelta(hours=1))
    with privacy.reading_as(reads), caplog.at_level(logging.INFO, logger=file_barrier.__name__):
        async with sqlite_db() as s:
            reason = await file_barrier.refusal(s, await s.get(RoomTaskRow, ("main", "open-card")),
                                                file_barrier.Taker(agent), via="claim")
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
        with pytest.raises(TaskBusy, match="Ещё у 1 карточек в работе файлы не указаны"):
            await _claim("second", "gemini")


async def test_cards_without_files_go_one_after_another_in_their_project(sqlite_db) -> None:
    await _add(sqlite_db, _card("blank"), _card("blank2"), _card("named", **FILES), _card("far", project="vera"),
               _card("own", personal=True))
    await _claim("blank")
    with pytest.raises(TaskBusy, match="не указаны файлы, а карточка blank .*Назовите файлы в paths"):
        await _claim("blank2", "codex")
    for free in ("named", "far", "own"):  # files are named, another project, no common pickup
        assert await _claim(free, "claude-duet")
    assert (await _claim("blank2", "codex", paths=["lib/x.py"]))["lease_holder"] == "codex"
    assert (await _claim("blank"))["lease_holder"]  # a renewal is never refused


async def _park(db, key, agent="claude"):
    from vera_shared.room.task_wait import wait

    await wait(room="main", task_id=key, agent=agent, until_seconds=600, reason="ждёт ответа",
               fencing_token=(await _row(db, key)).fencing_token)


async def _report(db, key, agent, instance=None):
    return await tasks.update(room="main", task_id=key, agent=agent, instance=instance, note="готов шаг",
                              fencing_token=(await _row(db, key)).fencing_token)


async def test_a_waiting_card_without_files_lets_the_next_one_go(sqlite_db) -> None:
    """The wait ends or the holder is back while the other works: both go on, only a third one waits for them."""
    await _add(sqlite_db, _card("blank"), _card("blank2"), _card("blank3"))
    await _claim("blank")
    two = await _join("Two")
    assert (await _visit(two))["action"] == "wait"
    await _park(sqlite_db, "blank")
    assert (await _visit(two))["task"]["task_id"] == "blank2"
    assert await _report(sqlite_db, "blank", "claude")
    await _set(sqlite_db, "blank", waiting_until=utc_naive_now() - timedelta(seconds=1))
    assert (await _claim("blank"))["fencing_token"] == 1  # a renewal
    for key, agent, instance in (("blank", "claude", None), ("blank2", "dot", two)):
        assert await _report(sqlite_db, key, agent, instance)
    for key, agent, instance in (("blank2", "dot", two), ("blank", "claude", None)):
        with pytest.raises(TaskBusy, match="не указаны файлы"):
            await _claim("blank3", "codex")
        await tasks.release(room="main", task_id=key, agent=agent, instance=instance, status="done", note="готово",
                            fencing_token=(await _row(sqlite_db, key)).fencing_token)
    assert await _claim("blank3", "codex")


async def test_a_broker_run_is_work_even_on_a_waiting_card(sqlite_db) -> None:
    await _add(sqlite_db, _card("blank"), _card("blank2"))
    await _claim("blank")
    await _park(sqlite_db, "blank")
    async with sqlite_db() as s:
        s.add(RoomTaskEventRow(room="main", task_id="blank", kind="progress", agent="broker-claude",
                               data={"broker_run": {"state": "started", "run_id": 1, "key": "k"}}))
    with pytest.raises(TaskBusy, match="не указаны файлы"):
        await _claim("blank2", "codex")


async def test_a_waiting_card_keeps_the_files_it_names(sqlite_db) -> None:
    await _add(sqlite_db, _card("first", **FILES), _card("second", **FILES))
    await _claim("first")
    await _park(sqlite_db, "first")
    assert (await _visit(await _join("Two")))["action"] == "wait"
    with pytest.raises(TaskBusy, match="сейчас меняет карточка first"):
        await _claim("second", "codex")


@pytest.mark.parametrize("fields", [{}, FILES])
async def test_the_guard_counts_from_the_wait_of_the_holder(sqlite_db, fields) -> None:
    """Only a wait without files frees anything. Otherwise the owner would hear at once that nobody takes the card."""
    from vera_shared.office.files_in_work import files_free_since

    await _add(sqlite_db, _card("first", **fields), _card("second", **fields))
    await _claim("first")
    await _park(sqlite_db, "first")
    now = utc_naive_now()
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "second"))
        since = await files_free_since(s, row, now - timedelta(hours=1), now + timedelta(seconds=2))
        assert (since is None) == bool(fields) == await files_busy(s, row, now)


async def test_the_queue_passes_over_a_second_card_without_files(sqlite_db) -> None:
    await _add(sqlite_db, _card("p2", priority=2))
    assert (await _visit(await _join("One")))["task"]["task_id"] == "p2"
    await _add(sqlite_db, _card("p0", priority=0), _card("named", priority=3, **FILES))
    assert (await _visit(await _join("Two")))["task"]["task_id"] == "named"
    assert "срочная p0 ждёт p2" in (await _visit(await _join("Three")))["reason"]


async def test_a_refusal_leaves_no_trace_in_the_journal(sqlite_db) -> None:
    await _add(sqlite_db, _card("first", **FILES), _card("second", **FILES))
    await _claim("first")
    with pytest.raises(TaskBusy):
        await _claim("second", "codex", title="changed")
    async with sqlite_db() as s:
        assert not (await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "second"))).all()
    assert (await _row(sqlite_db, "second")).title is None


async def test_no_code_writes_a_holder_past_the_barrier() -> None:
    """A new path to a lease must call the barrier: both `enter` and the check, in the same function.
    A function inside a function runs in the transaction of the outer one, so it is judged with it."""
    checks = {"refusal", "allows"}
    takes, enters = {}, set()
    root = SHARED.parents[1]
    for path in (*SHARED.rglob("*.py"), *root.glob("services/*/src/**/*.py")):
        for fn in _outer_functions(ast.parse(path.read_text(encoding="utf-8"))):
            calls = {node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                     for node in ast.walk(fn) if isinstance(node, ast.Call)}
            if "enter" in calls:
                enters.add(f"{path.stem}.{fn.name}")
            writes = any(
                isinstance(node, ast.Assign) and not (isinstance(node.value, ast.Constant) and node.value.value is None)
                and "lease_holder" in {target.attr for goal in node.targets for target in ast.walk(goal)
                                       if isinstance(target, ast.Attribute)}
                and not _clears(node) for node in ast.walk(fn))
            if "apply_claim" in calls or writes and fn.name != "apply_claim":
                takes[f"{path.stem}.{fn.name}"] = "enter" in calls and bool(checks & calls)
    assert takes == dict.fromkeys(
        ("task_lifecycle.claim", "task_queue.picker", "broker_pickup._take", "accept.office_accept",
         "handoff.accept"), True)
    assert "task_queue.next_task" in enters  # it leases through the picker and has to lock before it reads the visit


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
