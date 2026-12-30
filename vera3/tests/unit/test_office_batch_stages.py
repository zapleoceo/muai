"""The board shows what really happens to each card of a batch: a lease is not the start of work."""
from __future__ import annotations

from datetime import timedelta

import pytest
from console_kit import client, console_app
from dashboard.console.live import LOOKBACK
from dashboard.console.queue_changes import queue_changes
from dashboard.console.queue_view import board_view, task_card
from sqlalchemy import event, func, select, update
from test_office_batch_delivery import (
    PR,
    _add,
    _ask,
    _events,
    _family,
    _finish,
    _give_back,
    _join,
    _progress,
    _row,
    coder,  # noqa: F401
    on,  # noqa: F401
)
from test_office_self_pickup import _card
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import batch_claims
from vera_shared.office.batch_stages import batch_stages
from vera_shared.room import task_progress, task_wait, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.privacy import mark_card
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SAME = {"paths": ["src/one.py"]}
# queries of one request without the stages; they include the passports, the review marks and what the open card waits for
# A cold delta also checks the journal revision for the shared read.
BOARD, DELTA, CARD = 15, 14, 20
PLAIN_BOARD = 13  # nobody has reported yet


async def _board() -> dict:
    return {item.task_id: item.batch for item in (await board_view()).items}


def _names(board) -> dict:
    return {key: found and found.stage for key, found in board.items()}


async def _taken(db, *cards, who="One"):
    await _add(db, *cards)
    one = await _join(who)
    assert len((await _ask(one))["batch"]["cards"]) == len(cards)
    return one


async def _wait(db, instance, key):
    await task_wait.wait(room="main", task_id=key, agent="dot", instance=instance, until_seconds=3600, reason="CI",
                         fencing_token=(await _row(db, key)).fencing_token)


async def _statements(db, path="/console/api/queue/board") -> tuple[int, dict]:
    calls: list[str] = []

    def capture(connection, cursor, statement, parameters, context, many):
        calls.append(statement)

    async with db() as s:
        engine = s.get_bind()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        async with client(console_app()) as api:
            reply = await api.get(path)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert reply.status_code == 200
    return len(calls), reply.json()


async def test_a_lease_is_not_a_start(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family())
    board = await _board()
    assert _names(board) == {"a1": "next", "a2": "given", "a3": "given"}
    for key, found in board.items():
        (claim,) = await _events(sqlite_db, key)
        assert (found.since, found.reported, found.after) == (claim.at, False, [])
    await _progress(sqlite_db, one, "a2")
    board = await _board()
    assert _names(board) == {"a1": "given", "a2": "active", "a3": "given"}
    (first,) = await _events(sqlite_db, "a2", "progress")
    await _progress(sqlite_db, one, "a2")
    assert board["a2"].since == (await _board())["a2"].since == first.at and board["a2"].reported


async def test_cards_with_common_files_wait_and_name_the_one_before(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(**SAME))
    board = await _board()
    assert _names(board) == {"a1": "next", "a2": "waiting", "a3": "waiting"}
    assert (board["a2"].after, board["a3"].after) == (["a1"], ["a1", "a2"]) and not board["a2"].after_hidden
    assert board["a3"].since == (await _events(sqlite_db, "a3"))[0].at
    await _progress(sqlite_db, one, "a1")
    await _finish("a1", "dot", one)
    (done,) = await _events(sqlite_db, "a1", "done")
    board = await _board()
    assert _names(board) == {"a2": "next", "a3": "waiting"} and board["a3"].after == ["a2"]
    assert board["a2"].since == done.at  # its turn, not the moment it was given


async def test_the_board_agrees_with_the_refusal_and_the_watchdog(sqlite_db, on) -> None:  # noqa: F811
    """Waiting is what not_its_turn refuses, next is what the watchdog asks about."""
    await _taken(sqlite_db, *_family(2, **SAME), _card("a3", refs=PR, paths=["b.py"]))
    board, now = await _board(), utc_naive_now()
    async with sqlite_db() as s:
        for row in await s.scalars(select(RoomTaskRow)):
            assert bool(await batch_claims.not_its_turn(s, row, now)) == (board[row.task_id].stage == "waiting")


async def test_a_declined_card_is_back_in_the_queue(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family())
    await _give_back(sqlite_db, one, "a1")
    await _progress(sqlite_db, one, "a2")
    await _give_back(sqlite_db, one, "a2")
    items = {item.task_id: item for item in (await board_view()).items}
    (gone,) = await _events(sqlite_db, "a1", "released")
    first, second = items["a1"], items["a2"]
    assert (first.batch.stage, first.batch.since, first.batch.reported) == ("returned", gone.at, False)
    assert first.state == "unassigned" and first.holder is None and not first.closed_24h
    assert second.batch.stage == "returned" and second.batch.reported
    assert items["a3"].batch.stage == "next"
    # another executor takes it alone: the old batch says nothing about the new lease
    await tasks.claim(room="main", task_id="a1", agent="codex", lease_seconds=600)
    assert (await _board())["a1"] is None


async def test_parked_and_blocked_let_the_next_go(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(**SAME))
    await _wait(sqlite_db, one, "a1")
    (parked,) = await _events(sqlite_db, "a1", "waiting")
    board = await _board()
    assert _names(board) == {"a1": "parked", "a2": "next", "a3": "waiting"}
    assert board["a1"].since == board["a2"].since == parked.at
    await task_progress.set_state(room="main", task_id="a2", agent="dot", instance=one, state="blocked", reason="нет доступа",
                                  fencing_token=(await _row(sqlite_db, "a2")).fencing_token)
    board = await _board()
    assert _names(board) == {"a1": "parked", "a2": "blocked", "a3": "next"}
    assert board["a2"].since == (await _events(sqlite_db, "a2", "blocked"))[0].at


async def test_a_reconnect_does_not_undo_the_start(sqlite_db, on) -> None:  # noqa: F811
    one = await _taken(sqlite_db, *_family(2))
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.kind == "claimed").values(
            at=utc_naive_now() - timedelta(minutes=10)))
    await _progress(sqlite_db, one, "a1")
    before = await _board()
    again = (await register_instance(principal="dot", label="One", session="One", client_info={"session": "One"},
                                     resume=one))["instance"]
    for key in ("a1", "a2"):
        await tasks.claim(room="main", task_id=key, agent="dot", instance=again, lease_seconds=900)
    after = await _board()
    assert (await _row(sqlite_db, "a1")).fencing_token == 2
    assert after["a1"] == before["a1"] and after["a1"].stage == "active"
    assert (after["a2"].stage, after["a2"].since) == ("given", before["a2"].since)


@pytest.mark.parametrize("marked", ["a1", "a2"])
async def test_the_number_of_a_personal_card_is_never_shown(sqlite_db, on, marked) -> None:  # noqa: F811
    await _taken(sqlite_db, *_family(**SAME))
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == marked).values(personal=True))
    _, board = await _statements(sqlite_db)
    last = next(item["batch"] for item in board["items"] if item["task_id"] == "a3")
    assert last["stage"] == "waiting" and last["after_hidden"] is True
    assert last["after"] == [key for key in ("a1", "a2") if key != marked] and marked not in str(last)


async def _delta_of(db, kind):
    """Only the last event of this kind is new: the window that is read again does not reach the older ones."""
    async with db() as s:
        last = await s.scalar(select(func.max(RoomTaskEventRow.id)).where(RoomTaskEventRow.kind == kind))
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.id == last).values(id=last + 1000))
    delta = await queue_changes(last + 1000 + LOOKBACK - 1, active_only=True)
    assert {item.task_id: item.batch for item in delta.items} == await _board()
    return delta


async def test_a_change_of_one_card_reaches_the_others(sqlite_db, on) -> None:  # noqa: F811
    """The journal has no event about a2 and a3, but their stages are new."""
    one = await _taken(sqlite_db, *_family(**SAME), who="One")
    await _progress(sqlite_db, one, "a1")
    await _finish("a1", "dot", one)
    delta = await _delta_of(sqlite_db, "done")
    assert _names({item.task_id: item.batch for item in delta.items}) == {"a2": "next", "a3": "waiting"}
    assert delta.removed == [["main", "a1"]]


async def test_a_personal_mark_reaches_the_cards_behind(sqlite_db, on) -> None:  # noqa: F811
    """The event of the mark names no lease."""
    await _taken(sqlite_db, *_family(**SAME))
    await mark_card(room="main", task_id="a1", personal=True, agent="owner")
    found = {item.task_id: item.batch for item in (await _delta_of(sqlite_db, "metadata_updated")).items}
    assert set(found) == {"a1", "a2", "a3"} and found["a2"].after == [] and found["a2"].after_hidden


async def test_the_open_card_shows_the_same_stage(sqlite_db, on) -> None:  # noqa: F811
    await _taken(sqlite_db, *_family(**SAME))
    assert (await task_card("main", "a2")).item.batch == (await _board())["a2"]


async def test_two_sessions_do_not_mix(sqlite_db, on) -> None:  # noqa: F811
    await _taken(sqlite_db, *_family(2, **SAME))
    other = [{"kind": "url", "ref": "https://github.com/o/r/pull/9"}]
    await _taken(sqlite_db, *(_card(f"b{n}", refs=other, paths=["b.py"]) for n in (1, 2)), who="Two")
    board = await _board()
    assert _names(board) == {"a1": "next", "a2": "waiting", "b1": "next", "b2": "waiting"}
    assert board["b2"].after == ["b1"]


async def test_an_expired_lease_has_no_stage(sqlite_db, on) -> None:  # noqa: F811
    await _taken(sqlite_db, *_family(2, **SAME))
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "a1").values(
            lease_until=utc_naive_now() - timedelta(minutes=1)))
    assert _names(await _board()) == {"a1": None, "a2": "next"}


@pytest.fixture
def cold_poll_reads(monkeypatch):
    # Always count the full projection, including when the previous request was fast.
    monkeypatch.setattr("dashboard.tasks_service._board._ttl", 0)
    monkeypatch.setattr("dashboard.console.queue_changes._changes._read._ttl", 0)


async def test_without_batches_answers_and_queries_are_as_before(sqlite_db, monkeypatch, cold_poll_reads) -> None:
    async def _never(*_args, **_kwargs):
        raise AssertionError("must not run")

    monkeypatch.delenv("OFFICE_PM_BATCHES", raising=False)
    monkeypatch.setattr("dashboard.console.waits.batch_stages", _never)
    monkeypatch.setattr("dashboard.console.live_repo.batch_mates", _never)
    await _add(sqlite_db, *_family())
    one = await _join("One")
    await _ask(one)
    await _progress(sqlite_db, one, "a1")
    await _give_back(sqlite_db, one, "a1")
    await _ask(one)
    for path, queries in (("queue/board", BOARD), ("queue/changes?since=0", DELTA), ("tasks/main/a1", CARD)):
        await _statements(sqlite_db, "/console/api/" + path)
        count, answer = await _statements(sqlite_db, "/console/api/" + path)
        items = answer["items"] if "items" in answer else [answer["item"]]
        assert items and all("batch" not in item for item in items)
        assert count == queries, path


async def test_query_count_does_not_grow_with_batches(sqlite_db, on, cold_poll_reads) -> None:  # noqa: F811
    async def count() -> int:
        await _statements(sqlite_db)
        found, board = await _statements(sqlite_db)
        assert all(item["batch"]["stage"] in ("next", "waiting") for item in board["items"])
        return found

    await _taken(sqlite_db, *_family(4, **SAME))
    small = await count()
    for n in range(6):
        link = [{"kind": "url", "ref": f"https://github.com/o/r/pull/{n + 10}"}]
        await _taken(sqlite_db, *(_card(f"c{n}{k}", refs=link, paths=[f"c{n}.py"]) for k in range(4)), who=f"S{n}")
    assert small == PLAIN_BOARD + 3 and await count() == small


async def test_stages_are_asked_for_named_cards_only(sqlite_db, on) -> None:  # noqa: F811
    await _taken(sqlite_db, *_family())
    async with sqlite_db() as s:
        assert set(await batch_stages(s, {("main", "a3")}, utc_naive_now())) == {("main", "a3")}
        assert await batch_stages(s, {("main", "gone")}, utc_naive_now()) == {}
