"""Several related cards for one request. Simultaneous requests are in the PostgreSQL test."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import event, select, update
from test_office_batch_queue import OTHER_PR, PR, _add, _finish, coder, on  # noqa: F401
from test_office_self_pickup import _card, _join, _next
from vera_mcp.short_views import taken_batch
from vera_shared.db import engine as engine_module
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import batch_claims, fitness
from vera_shared.office.batch_claims import WAIT_LEASE
from vera_shared.office.batch_delivery import MAX_CARDS, BatchDelivery, batch_limit
from vera_shared.office.batches import Card, bonds
from vera_shared.office.waiting_cards import waiting_cards
from vera_shared.room import privacy, task_progress, task_wait, tasks, watchdog
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.room.task_errors import TaskBusy
from vera_shared.room.visit import idle_hint, visit_work
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
JIRA = [{"kind": "url", "ref": "https://x.atlassian.net/browse/AB-12"}]
FAR = utc_naive_now() + timedelta(days=30)


async def _ask(instance, batch=MAX_CARDS, lease_seconds=900):
    return await visit_work(room="main", agent="dot", instance=instance, project=None, session=None, account=None,
                            lease_seconds=lease_seconds, batch=batch)


def _ids(result):
    ids = [card["task_id"] for card in result["batch"]["cards"]]
    assert ids == [result["task"]["task_id"], *(task["task_id"] for task in result["batch"]["tasks"])]
    return ids


async def _row(db, key):
    async with db() as s:
        return await s.get(RoomTaskRow, ("main", key))


async def _set(db, key, **fields):
    async with db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == key).values(**fields))


async def _events(db, key, kind="claimed"):
    async with db() as s:
        return list(await s.scalars(select(RoomTaskEventRow).where(
            RoomTaskEventRow.task_id == key, RoomTaskEventRow.kind == kind).order_by(RoomTaskEventRow.id)))


async def _give_back(db, instance, key):
    await tasks.release(room="main", task_id=key, agent="dot", instance=instance, status="open",
                        fencing_token=(await _row(db, key)).fencing_token, note="не мой профиль")


async def _progress(db, instance, key):
    await task_progress.progress(room="main", task_id=key, agent="dot", instance=instance, result="шаг",
                                 fencing_token=(await _row(db, key)).fencing_token)


async def _listen(db, *instances, **mark):
    async with db() as s:
        for handle in instances:
            row = await s.get(RoomLeaseInstanceRow, handle.split("~")[0])
            row.client_info = {**row.client_info, "_office_listener": {
                "epoch": row.epoch, "session": row.client_info["session"], "room": "main", "pool": True,
                "at": utc_naive_now().isoformat(), **mark}}


def _family(count=3, **fields):
    """One result, separate files: the cards depend on nothing but the common link."""
    return [_card(f"a{n}", refs=PR, **{"paths": [f"src/a{n}.py"]} | fields) for n in range(1, count + 1)]


async def test_related_cards_come_with_a_manifest(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(), _card("b1", refs=OTHER_PR), _card("alone"))
    one = await _join("One")
    result = await _ask(one)
    assert result["action"] == "claimed" and _ids(result) == ["a1", "a2", "a3"]
    assert "batch.cards" in result["reason"]
    for card in result["batch"]["cards"]:
        (claim,), row = await _events(sqlite_db, card["task_id"]), await _row(sqlite_db, card["task_id"])
        assert claim.data["batch"] == result["batch"]["id"] and claim.data["via"] == "next"
        assert claim.fencing_token == row.fencing_token == card["fencing_token"] == 1
        assert row.holder_instance == one.split("~")[0] and card["lease_until"] == row.lease_until.isoformat()
        assert (card["state"], card["after"], card["bound_by"]) == ("active", [], [f"общая ссылка {PR[0]['ref']}"])
    assert (await _row(sqlite_db, "b1")).status == "open"
    short = taken_batch(result["batch"])["batch"]
    assert "task_finish" in short["rule"] and "room_task" not in short["rule"]
    assert short["cards"] == result["batch"]["cards"] and [t["task_id"] for t in short["tasks"]] == ["a2", "a3"]


@pytest.mark.parametrize("project", ["SIM", "Veranda", "Vera", "AIbroker", "academy"])
async def test_every_project_has_batches_and_independent_ones_go_in_parallel(sqlite_db, on, project) -> None:  # noqa: F811
    """Neither of the lists of projects names these: they decide how cards are handed out, not what goes together."""
    others = [_card(key, project, priority=3, refs=OTHER_PR) for key in ("b1", "b2")]
    await _add(sqlite_db, *_family(2, project=project), *others, _card("held", project, recovery_hold=True, refs=PR))
    server = await _join("Server", "broker-claude")
    assert await _next("broker-claude", server) is None  # a batch opens no project to a server executor
    first, second = await _ask(await _join("One")), await _ask(await _join("Two"))
    assert (_ids(first), _ids(second)) == (["a1", "a2"], ["b1", "b2"])
    assert first["batch"]["id"] != second["batch"]["id"]


async def test_what_was_finished_in_any_project_leads_to_its_related_card(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, _card("a1", "SIM", priority=1, refs=PR), _card("b1", "SIM"), _card("a2", "SIM", priority=3, refs=PR))
    one = await _join("One")
    assert await _next(instance=one) == "a1"
    await _finish("a1", "dot", one)
    assert await _next(instance=one) == "a2"


@pytest.mark.parametrize("mode", ["", "off", "shadow"])
async def test_the_switch_decides_not_the_argument(sqlite_db, monkeypatch, mode) -> None:
    async def _never(*_args, **_kwargs):
        raise AssertionError("must not run")

    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    monkeypatch.setattr(batch_claims, "batch_id", _never)
    monkeypatch.setattr(batch_claims, "_in_hand", _never)
    monkeypatch.setattr(BatchDelivery, "fill", _never)
    await _add(sqlite_db, *_family())
    one, two = await _join("One"), await _join("Two")
    asked, plain = await _ask(one), await _ask(two, batch=None)
    assert set(asked) == set(plain) == {"action", "task", "reason"} and asked["reason"] == plain["reason"]
    assert set(asked["task"]) == set(plain["task"])
    for key in ("a1", "a2"):
        assert set((await _events(sqlite_db, key))[0].data) == {"via", "instance_id"}
    assert set(await _ask(one)) == {"action", "task", "reason", "state"}
    await _progress(sqlite_db, one, "a1")
    await _finish("a1", "dot", one)


async def test_without_the_argument_one_card_is_given(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family())
    result = await _ask(await _join("One"), batch=None)
    assert set(result) == {"action", "task", "reason"} and "batch" not in result["task"]
    assert "batch" not in (await _events(sqlite_db, "a1"))[0].data
    assert (await _row(sqlite_db, "a2")).status == "open"


async def test_the_server_limits_the_number(sqlite_db, on) -> None:  # noqa: F811
    assert [batch_limit(n) for n in (1, 2, 4, 100)] == [1, 2, MAX_CARDS, MAX_CARDS]
    await _add(sqlite_db, *_family(7))
    assert len(_ids(await _ask(await _join("One"), batch=100))) == MAX_CARDS
    assert _ids(await _ask(await _join("Two"), batch=1)) == ["a5"]


async def test_the_retry_shows_the_same_batch(sqlite_db, on) -> None:  # noqa: F811
    """The first answer was lost. The second one gives the same leases, not a second batch."""
    await _add(sqlite_db, *_family(), *(_card(f"b{n}", refs=OTHER_PR) for n in (1, 2)))
    one = await _join("One")
    first, again = await _ask(one), await _ask(one)
    assert again["action"] == "continue" and again["batch"] == first["batch"] and len(_ids(again)) == 3
    assert (await _ask(one, batch=None))["batch"] == first["batch"]  # the number was named, so nothing is hidden


@pytest.mark.parametrize("fields", [
    {"status": "blocked"}, {"recovery_hold": True}, {"depends_on": ["gone"]}, {"depends_on": ["a1"]},
    {"waiting_until": FAR}, {"waiting_decision_owner": "owner"}, {"pending_handoff_to": "codex"},
    {"auto_pickup": False}, {"personal": True}, {"project": "sinos"}, {"refs": [*PR, *JIRA]}, {"key": "sintos-9"},
])
async def test_a_card_that_may_not_start_is_never_named(sqlite_db, on, fields) -> None:  # noqa: F811
    card = _card(**{"key": "xx-1", "refs": PR, "paths": ["x.py"]} | fields)
    key = card.task_id
    await _add(sqlite_db, *_family(1, priority=1), card, _card("a3", refs=PR, priority=3, paths=["y.py"]))
    before = await _row(sqlite_db, key)
    result = await _ask(await _join("One"))
    assert _ids(result) == ["a1", "a3"] and key not in str(result)
    after = await _row(sqlite_db, key)
    assert (after.fencing_token, after.updated_at) == (before.fencing_token, before.updated_at)
    assert await _events(sqlite_db, key) == []


async def test_a_paused_card_stays_out(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family())
    await pause_by_owner(room="main", task_id="a2", reason="позже")
    assert _ids(await _ask(await _join("One"))) == ["a1", "a3"]


async def test_a_personal_first_card_stays_alone(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, _card("own", personal=True, refs=PR, priority=0), *_family())
    assert _ids(await _ask(await _join("DOT"))) == ["own"]


async def test_every_card_is_checked_against_the_passport(sqlite_db, on, monkeypatch) -> None:  # noqa: F811
    async def _withheld(_s, row, _instance):
        return fitness.Needs(windows=row.task_id == "a2")

    monkeypatch.setattr(fitness, "withheld", _withheld)
    await _add(sqlite_db, *_family())
    assert _ids(await _ask(await _join("One"))) == ["a1", "a3"]


async def test_a_card_changed_after_the_plan_is_judged_anew(sqlite_db, on, monkeypatch) -> None:  # noqa: F811
    fill = BatchDelivery.fill

    async def _late(self, s, *args):
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "a2").values(personal=True))
        await fill(self, s, *args)

    monkeypatch.setattr(BatchDelivery, "fill", _late)
    await _add(sqlite_db, *_family())
    assert _ids(await _ask(await _join("DOT"))) == ["a1", "a3"]


async def test_a_failure_takes_back_one_card_only(sqlite_db, on, monkeypatch, caplog) -> None:  # noqa: F811
    from vera_shared.room import queue_picker

    record = queue_picker.record_event

    async def _broken(s, **fields):
        written = await record(s, **fields)
        if fields["task_id"] == "a2":
            raise RuntimeError("secret")
        return written

    monkeypatch.setattr(queue_picker, "record_event", _broken)
    await _add(sqlite_db, *_family())
    assert _ids(await _ask(await _join("One"))) == ["a1", "a3"]
    row = await _row(sqlite_db, "a2")
    assert (row.status, row.fencing_token, row.lease_holder) == ("open", 0, None)
    assert await _events(sqlite_db, "a2") == []
    assert "batch card left out: RuntimeError" in caplog.text and "secret" not in caplog.text


async def test_files_of_another_session_are_not_touched(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, _card("held", priority=0, paths=["src/a.py"]))
    await _ask(await _join("Other"))
    await _add(sqlite_db, _card("a1", refs=PR), _card("a2", refs=PR, paths=["src"]),
               _card("a3", refs=PR, paths=["lib"]))
    assert _ids(await _ask(await _join("One"))) == ["a1", "a3"]


def _order(result):
    return {card["task_id"]: (card["state"], card["after"]) for card in result["batch"]["cards"]}


async def test_cards_with_common_files_go_one_after_another(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, _card("a1", paths=["src"], refs=PR), _card("a2", paths=["src/a.py"]),
               _card("a3", paths=["lib"], refs=PR), _card("a4", paths=["src/a.py"]))
    one = await _join("One")
    result = await _ask(one)
    assert _order(result) == {"a1": ("active", []), "a2": ("waiting", ["a1"]), "a3": ("active", []),
                              "a4": ("waiting", ["a1", "a2"])}
    assert "субагент" in result["batch"]["rule"]
    await _progress(sqlite_db, one, "a3")  # its files are its own
    with pytest.raises(TaskBusy, match="not_your_turn: сначала a1, a2"):
        await _progress(sqlite_db, one, "a4")
    with pytest.raises(TaskBusy, match="not_your_turn: сначала a1[.]"):
        await _finish("a2", "dot", one)
    with pytest.raises(TaskBusy, match="not_your_turn"):
        await tasks.update(room="main", task_id="a2", agent="dot", instance=one, fencing_token=1, note="готово")
    await tasks.update(room="main", task_id="a2", agent="dot", instance=one, fencing_token=1, extend_seconds=900)
    await _finish("a1", "dot", one)
    await _progress(sqlite_db, one, "a2")
    assert _order(await _ask(one))["a4"] == ("waiting", ["a2"])
    await tasks.release(room="main", task_id="a2", agent="dot", instance=one, fencing_token=1, status="blocked")
    await _finish("a4", "dot", one)


async def test_a_parked_card_lets_the_next_one_go_on(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(2, paths=["a.py"]))
    one = await _join("One")
    await _ask(one)
    await _park(one, "a1", 900)
    await _progress(sqlite_db, one, "a2")


async def test_a_card_hidden_after_the_claim_still_stands_first(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(3, paths=["a.py"]))
    one = await _join("One")
    await _ask(one)
    await _set(sqlite_db, "a1", personal=True)
    with privacy.reading_as(False):
        async with sqlite_db() as s:
            seen = await batch_claims.held_batch(s, await s.get(RoomTaskRow, ("main", "a2")), utc_naive_now())
        assert _order({"batch": seen}) == {"a2": ("waiting", [batch_claims.HIDDEN]),
                                           "a3": ("waiting", [batch_claims.HIDDEN, "a2"])}
        assert "'a1'" not in str(seen)  # quoted: the random id of the batch may contain a1
        with pytest.raises(TaskBusy, match="сначала другая карточка") as refused:
            await _progress(sqlite_db, one, "a2")
    assert "a1" not in str(refused.value)
    assert _order({"batch": (await _ask(one))["batch"]})["a2"] == ("waiting", ["a1"])


@pytest.mark.parametrize(("files", "waits"), [(["a.py"], True), ([], True), (["z.py"], False)])
async def test_a_card_taken_beside_the_batch_waits_for_it(sqlite_db, on, files, waits) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(2, paths=["a.py"]))
    one = await _join("One")
    await _ask(one)
    await _add(sqlite_db, _card("z", paths=files))
    await tasks.claim(room="main", task_id="z", agent="dot", instance=one, lease_seconds=900)
    if waits:
        with pytest.raises(TaskBusy, match="not_your_turn: сначала a1, a2"):
            await _progress(sqlite_db, one, "z")
        for key in ("a1", "a2"):
            await _finish(key, "dot", one)
    await _progress(sqlite_db, one, "z")


async def test_cards_without_files_are_never_independent(sqlite_db, on) -> None:  # noqa: F811
    """They join only through another bond, and then they wait for each other and for every card with files."""
    await _add(sqlite_db, _card("a1", depends_on=["d"]), _card("a2", depends_on=["d"]),
               _card("a3", depends_on=["d"], paths=["a.py"]), _card("c"), _card("d", status="done"))
    one = await _join("One")
    result = await _ask(one)
    assert _order(result) == {"a1": ("active", []), "a2": ("waiting", ["a1"]), "a3": ("waiting", ["a1", "a2"])}
    assert result["batch"]["cards"][2]["bound_by"] == ["общая зависимость d"]
    await tasks.claim(room="main", task_id="a1", agent="dot", instance=one, lease_seconds=900, paths=["x.py"])
    await tasks.claim(room="main", task_id="a2", agent="dot", instance=one, lease_seconds=900, paths=["y.py"])
    assert _order(await _ask(one)) == dict.fromkeys(("a1", "a2", "a3"), ("active", []))


async def test_bonds_name_a_direct_dependency_and_files() -> None:
    one, two = Card.of(_card("a1", paths=["a"])), Card.of(_card("a2", depends_on=["a1"], paths=["a/b"]))
    assert bonds(two, [one]) == ["зависит от a1", "общие файлы с a1"]
    assert bonds(one, [two]) == ["от неё зависит a2", "общие файлы с a2"]


async def test_a_declined_card_leaves_and_the_rest_stay(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(), _card("c", priority=3))
    one, two = await _join("One"), await _join("Two")
    await _ask(one)
    await _give_back(sqlite_db, one, "a2")
    assert _ids(await _ask(one)) == ["a1", "a3"]
    # others get it at once, also when they ask for one card. Unrelated work is better, so it goes first
    assert (await _ask(two, batch=None))["task"]["task_id"] == "c"
    assert (await _ask(await _join("Three"), batch=None))["task"]["task_id"] == "a2"


async def test_a_declined_card_does_not_come_back(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family())
    one = await _join("One")
    await _ask(one)
    for key in ("a2", "a3", "a1"):
        await _give_back(sqlite_db, one, key)
    assert (await _ask(one))["action"] == "wait" == (await _ask(one, batch=None))["action"]
    await _listen(sqlite_db, one)
    assert await idle_hint("main", "dot", one, "One") is False  # a hint would send the session in circles
    await _listen(sqlite_db, one, pool=False)
    assert _ids(await _ask(await _join("Two"))) == ["a1", "a2", "a3"]


async def test_a_card_given_back_without_a_batch_comes_again(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(1))
    one = await _join("One")
    await _ask(one, batch=None)
    await _give_back(sqlite_db, one, "a1")
    assert (await _ask(one, batch=None))["task"]["task_id"] == "a1"


@pytest.mark.parametrize("worked", [False, True])
async def test_a_decline_is_no_second_alarm(sqlite_db, on, worked) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(2))
    one = await _join("One")
    await _ask(one)
    if worked:
        await _progress(sqlite_db, one, "a2")
    await _give_back(sqlite_db, one, "a2")
    async with sqlite_db() as s:
        found, _ = await waiting_cards(s, "main", utc_naive_now() + timedelta(hours=1), told={"a2": 0})
    assert ("a2" in {card.task_id for card in found}) == worked


async def _watch(db, minutes):
    """The watchdog of a moment in the future. Returns the cards somebody was asked about."""
    async with db() as s:
        before = set(await s.scalars(select(RoomMessageRow.id)))
    await watchdog.run_once(utc_naive_now() + timedelta(minutes=minutes))
    async with db() as s:
        return [row.task_id for row in await s.scalars(select(RoomMessageRow)) if row.id not in before]


async def _park(instance, key, seconds):
    await task_wait.wait(room="main", task_id=key, agent="dot", instance=instance, fencing_token=1,
                         until_seconds=seconds, reason="CI")


async def test_a_parked_card_does_not_hold_the_rest_in_silence(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(3))
    one = await _join("One")
    await _ask(one)
    for key in ("a2", "a3"):
        await _set(sqlite_db, key, lease_until=utc_naive_now() + timedelta(minutes=1))
    await _park(one, "a1", 7 * 86400)
    kept = (await _row(sqlite_db, "a2")).lease_until
    assert kept - utc_naive_now() > timedelta(minutes=29)  # time to turn to the next card
    await tasks.update(room="main", task_id="a1", agent="dot", instance=one, extend_seconds=14400, fencing_token=1)
    assert (await _row(sqlite_db, "a2")).lease_until == kept
    await _set(sqlite_db, "a2", lease_until=FAR)
    await _park(one, "a1", 7 * 86400)
    assert await _watch(sqlite_db, 26) == ["a2"]


async def test_when_all_are_parked_nobody_is_asked(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(2))
    one = await _join("One")
    await _ask(one)
    for key in ("a1", "a2"):
        await _park(one, key, 86400)
    assert await _watch(sqlite_db, 26) == []


async def test_a_dead_session_loses_the_waiting_cards_in_half_an_hour(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(4))
    result = await _ask(await _join("One"), lease_seconds=4 * 3600)
    limit = (utc_naive_now() + WAIT_LEASE).isoformat()
    assert all(card["lease_until"] < limit for card in result["batch"]["cards"][1:])
    assert await _watch(sqlite_db, 26) == ["a1"]
    assert await _watch(sqlite_db, 31) == []
    assert [(await _row(sqlite_db, f"a{n}")).status for n in range(1, 5)] == ["in_progress", "open", "open", "open"]
    assert (await _ask(await _join("Two")))["task"]["task_id"] == "a2"


async def test_work_on_one_card_keeps_the_others(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(3))
    one = await _join("One")
    await _ask(one)

    async def _renew():
        await tasks.claim(room="main", task_id="a1", agent="dot", instance=one, lease_seconds=900)

    async def _extend():
        await tasks.update(room="main", task_id="a1", agent="dot", instance=one, extend_seconds=900, fencing_token=1)

    async def _report():
        await _progress(sqlite_db, one, "a1")

    async def _done():
        await _finish("a1", "dot", one)

    for sign in (_renew, _extend, _report, _done):
        for key in ("a2", "a3"):
            await _set(sqlite_db, key, lease_until=utc_naive_now() + timedelta(minutes=1))
        await sign()
        for key in ("a2", "a3"):
            left = (await _row(sqlite_db, key)).lease_until - utc_naive_now()
            assert timedelta(minutes=29) < left <= WAIT_LEASE, sign.__name__
    assert _ids(await _ask(one)) == ["a2", "a3"]


async def test_a_waiting_card_given_back_keeps_the_others(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(3))
    one = await _join("One")
    await _ask(one)
    await _park(one, "a1", 86400)
    for key in ("a2", "a3"):
        await _set(sqlite_db, key, lease_until=utc_naive_now() + timedelta(minutes=5))
    await _give_back(sqlite_db, one, "a1")
    assert (await _row(sqlite_db, "a1")).waiting_until
    for key in ("a2", "a3"):
        assert (await _row(sqlite_db, key)).lease_until > utc_naive_now() + timedelta(minutes=29)


async def test_only_live_cards_of_the_batch_are_prolonged(sqlite_db, on) -> None:  # noqa: F811
    """A longer lease is not cut, a lost card is not revived, a card outside the batch has its own term."""
    await _add(sqlite_db, *_family(3), _card("extra"))
    one, now = await _join("One"), utc_naive_now()
    await _ask(one)
    await tasks.claim(room="main", task_id="extra", agent="dot", instance=one, lease_seconds=60)
    terms = {"a2": now + timedelta(hours=3), "a3": now - timedelta(minutes=1), "extra": now + timedelta(minutes=5)}
    for key, until in terms.items():
        await _set(sqlite_db, key, lease_until=until)
    await _progress(sqlite_db, one, "a1")
    assert {key: (await _row(sqlite_db, key)).lease_until for key in terms} == terms


async def test_one_card_of_the_batch_is_asked_about_at_a_time(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(4))
    one = await _join("One")
    await _ask(one)
    for n in range(1, 5):
        await _set(sqlite_db, f"a{n}", lease_until=utc_naive_now() + timedelta(hours=8))
    assert await _watch(sqlite_db, 26) == ["a1"]
    assert await _watch(sqlite_db, 200) == []  # one request, no stream
    past = utc_naive_now() - timedelta(minutes=40)
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskEventRow).values(at=past))
    await _finish("a1", "dot", one)
    assert await _watch(sqlite_db, 24) == []  # the turn of the next card starts when this one ends
    assert await _watch(sqlite_db, 26) == ["a2"]
    await _progress(sqlite_db, one, "a4")  # the session chose another card, so that one is led now
    assert await _watch(sqlite_db, 26) == ["a4"]


async def test_a_reconnect_keeps_the_batch(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(3))
    one = await _join("One")
    first = await _ask(one)
    again = (await register_instance(principal="dot", resume=one))["instance"]
    assert (await _ask(again))["action"] == "rebind"
    for key in ("a1", "a2", "a3"):
        await tasks.claim(room="main", task_id=key, agent="dot", instance=again, lease_seconds=900)
    result = await _ask(again)
    assert _ids(result) == ["a1", "a2", "a3"] and result["batch"]["id"] == first["batch"]["id"]
    await _give_back(sqlite_db, again, "a2")
    for key in ("a1", "a3"):
        await _finish(key, "dot", again)
    assert (await _ask(again))["action"] == "wait"


async def test_idle_sessions_keep_a_card_each(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(4))
    one, two, three = [await _join(name) for name in ("One", "Two", "Three")]
    await _listen(sqlite_db, two, three)
    assert _ids(await _ask(one)) == ["a1", "a2"]
    assert (await _ask(two))["action"] == (await _ask(three))["action"] == "claimed"


@pytest.mark.parametrize("why", ["polls only", "gone", "busy", "unsuitable"])
async def test_only_idle_and_suitable_sessions_count(sqlite_db, on, monkeypatch, why) -> None:  # noqa: F811
    one, two = await _join("One"), await _join("Two")
    if why == "busy":
        await _add(sqlite_db, _card("other", priority=0))
        await _ask(two)
    await _add(sqlite_db, *_family(3))
    await _listen(sqlite_db, two, **{"polls only": {"pool": False}, "gone": {
        "at": (utc_naive_now() - timedelta(hours=1)).isoformat()}}.get(why, {}))
    if why == "unsuitable":
        async def _withheld(_s, _row, instance):
            return fitness.Needs(code=instance == two.split("~")[0])

        monkeypatch.setattr(fitness, "withheld", _withheld)
    assert len(_ids(await _ask(one))) == 3


async def test_a_card_nobody_else_could_start_is_taken_anyway(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(3, paths=["a.py"]))
    one, two = await _join("One"), await _join("Two")
    await _listen(sqlite_db, two)
    assert _ids(await _ask(one)) == ["a1", "a2", "a3"]


async def test_cards_left_for_others_must_be_startable(sqlite_db, on) -> None:  # noqa: F811
    """A card that waits for something, or whose files the batch holds, is no work for an idle session."""
    await _add(sqlite_db, _card("a1", refs=PR, paths=["src/a.py"]), _card("a2", refs=PR, paths=["b.py"]),
               _card("stuck", depends_on=["gone"]), _card("same", priority=3, paths=["src/a.py"]),
               _card("mine", personal=True))
    one, two = await _join("One"), await _join("Two")
    await _listen(sqlite_db, two)
    assert _ids(await _ask(one)) == ["a1", "same"]


async def test_an_urgent_card_does_not_stand_behind_a_batch(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, _card("a1", priority=0, refs=PR), _card("a2", refs=PR), _card("p0", priority=0))
    one = await _join("One")
    assert _ids(await _ask(one)) == ["a1"]
    await _finish("a1", "dot", one)
    assert (await _ask(one))["task"]["task_id"] == "p0"


async def test_two_sessions_lead_two_batches(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(3), *(_card(f"b{n}", refs=OTHER_PR, paths=["b.py"]) for n in (1, 2)))
    assert _ids(await _ask(await _join("One"))) == ["a1", "a2", "a3"]
    assert _ids(await _ask(await _join("Two"))) == ["b1", "b2"]


async def test_the_work_of_another_session_is_not_split_up(sqlite_db, on) -> None:  # noqa: F811
    """a2 is related to both, so it is left to the session that already leads its result."""
    await _add(sqlite_db, _card("b1", priority=0, refs=OTHER_PR, paths=["b.py"]))
    await _ask(await _join("Other"), batch=None)
    await _add(sqlite_db, _card("a1", refs=PR), _card("a2", refs=[*PR, *OTHER_PR], paths=["a.py"]),
               _card("a3", refs=PR))
    assert _ids(await _ask(await _join("One"))) == ["a1", "a3"]


async def test_the_worst_queue_costs_a_limited_number_of_queries(sqlite_db, on) -> None:  # noqa: F811
    await _add(sqlite_db, *_family(1), *(_card(f"x{n:03}", refs=PR, depends_on=["gone"]) for n in range(100)))
    await _listen(sqlite_db, *[await _join(f"Idle{n}") for n in range(15)])
    one, seen = await _join("One"), []
    engine = engine_module._engine.sync_engine

    def _count(*_args):
        seen.append(1)

    event.listen(engine, "before_cursor_execute", _count)
    try:
        assert _ids(await _ask(one)) == ["a1"]
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert len(seen) < 150, len(seen)


async def test_a_request_that_cannot_be_recognised_again_gets_one_card(sqlite_db, on) -> None:  # noqa: F811
    """Without the visit a repeated request takes new work, so it must not take whole batches."""
    from vera_shared.room.task_queue import next_task

    await _add(sqlite_db, *_family())
    task = await next_task(room="main", agent="dot", project=None, session=None, account=None, lease_seconds=900,
                           instance=await _join("One"), batch=4)
    assert task["task_id"] == "a1" and "batch" not in task and (await _row(sqlite_db, "a2")).status == "open"


async def test_a_card_read_before_its_lock_is_read_again(sqlite_db, on, monkeypatch) -> None:  # noqa: F811
    """The check of fairness has loaded a2 already. Its state under the lock decides, not that copy."""
    leaves, loaded = BatchDelivery._leaves_enough, []  # a session forgets a row that nobody refers to

    async def _changed(self, s, mate, *args):
        loaded.append(await s.get(RoomTaskRow, ("main", mate.task_id)))
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "a2").values(
            recovery_hold=True).execution_options(synchronize_session=False))
        return await leaves(self, s, mate, *args)

    monkeypatch.setattr(BatchDelivery, "_leaves_enough", _changed)
    await _add(sqlite_db, *_family())
    assert _ids(await _ask(await _join("One"))) == ["a1", "a3"]
