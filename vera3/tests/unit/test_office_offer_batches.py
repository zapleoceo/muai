"""An offer to a session that named its number carries related cards. Races are in the PostgreSQL test."""
from __future__ import annotations

from datetime import timedelta

import pytest
from office_e4_synthetic import (
    accept_offer,
    offered,
    ready_executor,
    router,
    set_policy,
)
from sqlalchemy import select, update
from test_office_accept import canary  # noqa: F401
from test_office_batch_queue import OTHER_PR, PR, _add, coder, on  # noqa: F401
from test_office_self_pickup import _card
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import batch_capacity
from vera_shared.office.batch_claims import WAIT_LEASE
from vera_shared.office.batch_delivery import MAX_CARDS, BatchDelivery
from vera_shared.office.batches import Card
from vera_shared.office.dispatch import live, offer_batches
from vera_shared.office.dispatch.accept import ACCEPT_LEASE_S
from vera_shared.office.dispatch.offer_batches import KEY, accepted_batch
from vera_shared.office.ports.executor import OfferLost
from vera_shared.office.registry import probing
from vera_shared.room import handoff, questions, task_wait, tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.visit import visit_work
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SECOND = timedelta(seconds=1)


def _family(count=3, name="a", refs=PR, **fields):
    return [_card(f"{name}{n}", "Office", refs=refs,
                  **{"paths": [f"{name}/{n}.py"], "created_at": utc_naive_now() - SECOND} | fields) for n in range(1, count + 1)]


async def _ask(handle, batch=None):
    return await visit_work(room="main", agent="claude", instance=handle, project=None, session=None, account=None,
                            lease_seconds=900, batch=batch)


async def _sessions(db, *numbers, **fields):
    """Ready executors. None: this one never named a number."""
    await set_policy(db, ["claude"])
    found = []
    for n, number in enumerate(numbers):
        handle = await ready_executor(session=f"S{n}", label=f"S{n}", client_info={"session": f"S{n}"}, **fields)
        if number:
            assert (await _ask(handle, number))["action"] == "wait"
        found.append(handle)
    return found


async def _offers(db, **where):
    async with db() as s:
        return list(await s.scalars(select(OfficeOfferRow).filter_by(**where).order_by(OfficeOfferRow.sent_at)))


async def _offer(db, key="a1"):
    return await offered(db, key)


def _who(offer, *handles):
    """The holder of the offer first: equal sessions are ranked by a random id."""
    return sorted(handles, key=lambda handle: handle.split("~")[0] != offer.executor_id)


async def _row(db, key):
    async with db() as s:
        return await s.get(RoomTaskRow, ("main", key))


async def _set(db, key, **fields):
    async with db() as s:
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == key).values(**fields))


async def _events(db, kind="claimed"):
    async with db() as s:
        return {e.task_id: e for e in await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == kind))}


async def _held(db, handle=None):
    async with db() as s:
        rows = await s.scalars(select(RoomTaskRow).where(RoomTaskRow.lease_until > utc_naive_now()))
        return sorted(r.task_id for r in rows if r.holder_instance and not handle or handle and r.holder_instance == handle.split("~")[0])


async def _accept(handle, offer, batch=None):
    from vera_shared.office.dispatch.accept import office_accept

    got = await office_accept("claude", handle, offer.offer_id, offer.offer_epoch, batch=batch)
    given = await accepted_batch(offer.offer_id, got)
    return got, given


def _keys(given):
    return [card["task_id"] for card in given["cards"]]


async def _give_back(db, handle, key):
    await tasks.release(room="main", task_id=key, agent="claude", instance=handle, status="open",
                        fencing_token=(await _row(db, key)).fencing_token, note="не мой профиль")


async def test_the_offer_announces_and_the_acceptance_gives_the_batch(sqlite_db, canary, on) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, 3)
    await _add(sqlite_db, *_family(4), _card("alone", "Office"))
    offer = await _offer(sqlite_db)
    assert await _held(sqlite_db) == [] and await _events(sqlite_db) == {}  # nothing is locked by the offer
    (seen,) = (await probing.office_wait("claude", one))["offers"]
    assert (seen[KEY]["cards"], seen[KEY]["priorities"]) == (3, [2, 2, 2]) and "batch=1" in seen[KEY]["rule"]
    assert set(seen) == {"offer_id", "offer_epoch", "expires_at", KEY}
    assert not any(word in str(seen[KEY]) for word in ("a1", "a2", "Office", PR[0]["ref"]))
    asked = await _ask(one)
    assert asked["action"] == "accept_offer" and asked[KEY] == seen[KEY] and seen[KEY]["rule"] in asked["reason"]
    now = utc_naive_now()
    got, given = await _accept(one, offer)
    assert got.task_id == "a1" and _keys(given) == ["a1", "a2", "a3"] == await _held(sqlite_db, one)
    claims = await _events(sqlite_db)
    assert {claims[key].data["batch"] for key in _keys(given)} == {given["id"]}
    assert claims["a1"].data["via"] == "office_accept" and claims["a2"].data["via"] == "offer"
    for card, seconds in zip(given["cards"], (ACCEPT_LEASE_S, *[WAIT_LEASE.total_seconds()] * 2), strict=True):
        row = await _row(sqlite_db, card["task_id"])
        assert card["fencing_token"] == row.fencing_token == claims[card["task_id"]].fencing_token == 1
        assert abs((row.lease_until - now).total_seconds() - seconds) < 30
    assert [task["task_id"] for task in given["tasks"]] == ["a2", "a3"]
    assert (await _ask(one))["batch"]["id"] == given["id"]  # the queue shows the same batch


async def _park(handle: str, key: str, fencing_token: int) -> None:
    await task_wait.wait(room="main", task_id=key, agent="claude", instance=handle,
                         fencing_token=fencing_token, until_seconds=3600, reason="Ожидается внешний результат")


async def _parked_executor(db, max_parallel: int):
    one, = await _sessions(db, 3, max_parallel=max_parallel)
    await _add(db, _card("old", "Office", paths=["old.py"], refs=OTHER_PR,
                               created_at=utc_naive_now() - SECOND))
    old, _ = await _accept(one, await _offer(db, "old"))
    assert (await _ask(one))["task"]["task_id"] == "old"
    await _park(one, "old", old.fencing_token)
    return one, old.fencing_token


@pytest.mark.parametrize("max_parallel", [2, 4])
async def test_waiting_lease_allows_the_next_offer_batch(sqlite_db, canary, on, max_parallel: int) -> None:  # noqa: F811
    one, _ = await _parked_executor(sqlite_db, max_parallel)
    parked = await _row(sqlite_db, "old")

    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    asked = await _ask(one)
    assert asked["action"] == "accept_offer" and asked.get(KEY, {"cards": 1})["cards"] == max_parallel - 1
    got, given = await _accept(one, offer)
    assert got.task_id == "a1"
    assert (_keys(given) if given else [got.task_id]) == [f"a{n}" for n in range(1, max_parallel)]
    still_waiting = await _row(sqlite_db, "old")
    assert (still_waiting.lease_until, still_waiting.waiting_until, still_waiting.fencing_token) == (
        parked.lease_until, parked.waiting_until, parked.fencing_token,
    )


@pytest.mark.parametrize("decision", ["expired", "answer", "handoff", "rebind"])
async def test_a_parked_lease_can_regain_priority(sqlite_db, canary, on, decision: str) -> None:  # noqa: F811
    one, token = await _parked_executor(sqlite_db, 4)
    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    assert (await _ask(one))["offer_id"] == offer.offer_id
    if decision == "expired":
        await _set(sqlite_db, "old", waiting_until=utc_naive_now() - SECOND)
    elif decision == "answer":
        asked = await questions.ask(room="main", task_id="old", agent="claude", instance=one,
                                    fencing_token=token, question="Согласовать следующий шаг?")
        await questions.answer(room="main", task_id="old", qid=asked["qid"], text="Продолжайте.")
    elif decision == "handoff":
        await handoff.offer(room="main", task_id="old", agent="claude", instance=one,
                            fencing_token=token, to_agent="dot")
    else:
        one = (await register_instance(principal="claude", resume=one))["instance"]

    if decision != "expired":
        assert (await _row(sqlite_db, "old")).waiting_until > utc_naive_now()
    result = await _ask(one)
    if decision == "rebind":
        assert result["action"] == "rebind" and result["task_id"] == "old"
    else:
        assert result["action"] == "continue" and result["task"]["task_id"] == "old"
        if decision == "answer":
            assert result["state"] == "answered" and "room_task_answer_ack" in result["reason"]
    assert await _held(sqlite_db, one) == ["old"]


@pytest.mark.parametrize("occupied_by", ["lease", "offer"])
async def test_extra_slot_is_recounted_at_batch_accept(sqlite_db, canary, on, occupied_by: str) -> None:  # noqa: F811
    one, _ = await _parked_executor(sqlite_db, 4)
    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    assert (await _ask(one))[KEY]["cards"] == 3
    await _add(sqlite_db, _card("other", "Office", paths=["other.py"], refs=OTHER_PR,
                               created_at=utc_naive_now() - SECOND))
    if occupied_by == "lease":
        other = await tasks.claim(room="main", task_id="other", agent="claude", instance=one,
                                  lease_seconds=900)
        await _park(one, "other", other["fencing_token"])
    else:
        await _offer(sqlite_db, "other")

    _, given = await _accept(one, offer)
    assert _keys(given) == ["a1", "a2"]
    assert await _held(sqlite_db, one) == (
        ["a1", "a2", "old", "other"] if occupied_by == "lease" else ["a1", "a2", "old"]
    )
    if occupied_by == "offer":
        assert len(await _offers(sqlite_db, task_id="other", state="sent")) == 1


@pytest.mark.parametrize("mode", ["", "shadow"])
async def test_without_the_mode_nothing_is_looked_at(sqlite_db, canary, monkeypatch, mode) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_PM_BATCHES", "on")
    one, = await _sessions(sqlite_db, 3)
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)

    async def _never(*_args, **_kwargs):
        raise AssertionError("must not run")

    for name in ("picker", "held_batch", "_announced", "with_open_offer", "declined_by"):
        monkeypatch.setattr(offer_batches, name, _never)
    monkeypatch.setattr(offer_batches, "batch_limit", lambda _asked: pytest.fail("must not run"))
    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    assert await live.offer_due(router(), "main", "a2") == 1  # each card has its own offer, as before
    assert set((await _events(sqlite_db, "offer_sent"))["a1"].data) == {
        "offer_id", "offer_epoch", "executor_id", "round"}
    for seen in (await probing.office_wait("claude", one))["offers"]:
        assert set(seen) == {"offer_id", "offer_epoch", "expires_at"}
    assert (await _ask(one))["reason"] == "Примите адресное предложение через office_accept до начала работы."
    _, given = await _accept(one, offer, batch=3)
    assert given is None and await _held(sqlite_db) == ["a1"]
    assert set((await _events(sqlite_db))["a1"].data) == {"via", "instance_id", "offer_id", "offer_epoch", "executor_id", "round"}


async def test_a_session_that_named_no_number_gets_one_card(sqlite_db, canary, on) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, None)
    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    assert KEY not in (await probing.office_wait("claude", one))["offers"][0]
    _, given = await _accept(one, offer, batch=4)
    assert given is None and await _held(sqlite_db) == ["a1"]


async def test_a_server_executor_gets_one_card(sqlite_db, canary, on, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "broker-claude:primary")
    one = await ready_executor("broker-claude")
    await set_policy(sqlite_db, ["broker-claude"])
    await _capacity(sqlite_db, one, 4)
    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    assert KEY not in (await _events(sqlite_db, "offer_sent"))["a1"].data
    await accept_offer(one, offer, "broker-claude")
    assert await _held(sqlite_db) == ["a1"]


async def _capacity(db, handle, cards):
    from vera_shared.db.models_room_lease import RoomLeaseInstanceRow

    async with db() as s:
        batch_capacity.settle(await s.get(RoomLeaseInstanceRow, handle.split("~")[0]), cards)


async def test_an_offer_that_announced_no_batch_gives_one_card(sqlite_db, canary, on) -> None:  # noqa: F811
    """The number was named after the offer: the session agreed to one card."""
    one, = await _sessions(sqlite_db, None)
    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    await _capacity(sqlite_db, one, 4)
    assert (await _accept(one, offer))[1] is None and await _held(sqlite_db) == ["a1"]


@pytest.mark.parametrize(("asked", "keys"), [(1, ["a1"]), (2, ["a1", "a2"]), (100, ["a1", "a2", "a3"])])
async def test_the_session_takes_fewer_and_never_more(sqlite_db, canary, on, asked, keys) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, 100)
    await _add(sqlite_db, *_family(3))
    offer = await _offer(sqlite_db)
    await _add(sqlite_db, _card("a4", "Office", refs=PR, paths=["late.py"], created_at=utc_naive_now()))
    await _accept(one, offer, asked)
    assert await _held(sqlite_db) == keys
    async with sqlite_db() as s:  # the number named once stays
        assert await offer_batches.capacity(s, one.split("~")[0]) == MAX_CARDS


async def test_a_refused_card_goes_to_others_first(sqlite_db, canary, on) -> None:  # noqa: F811
    named = await _sessions(sqlite_db, 3, 3)
    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    one, two = _who(offer, *named)
    await _accept(one, offer)
    await _give_back(sqlite_db, one, "a2")
    assert (await _events(sqlite_db, "released"))["a2"].text == "не мой профиль"
    assert await _held(sqlite_db, one) == ["a1", "a3"]
    async with sqlite_db() as s:
        ranked = [one.split("~")[0], two.split("~")[0]]
        assert await offer_batches.other_sessions_first(
            s, await s.get(RoomTaskRow, ("main", "a2")), ranked, utc_naive_now()) == ranked[1:]
    assert (await _ask(two))["task"]["task_id"] == "a2"


@pytest.mark.parametrize("back", [False, True])
async def test_a_repeated_accept_gives_the_same_batch(sqlite_db, canary, on, back) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, 2, max_parallel=4)
    await _add(sqlite_db, *_family(5))
    offer = await _offer(sqlite_db)
    first = await _accept(one, offer)
    if back:
        await _give_back(sqlite_db, one, "a2")
    again = await _accept(one, offer)
    assert again[0] == first[0] and again[1]["id"] == first[1]["id"]
    assert back and _keys(again[1]) == ["a1"] or again[1] == first[1]
    assert await _held(sqlite_db, one) == (["a1"] if back else ["a1", "a2"])  # a repeat adds nothing
    assert len(await _events(sqlite_db)) == 2


FAR = utc_naive_now() + timedelta(days=30)


@pytest.mark.parametrize("fields", [
    {"status": "blocked"}, {"personal": True}, {"recovery_hold": True}, {"waiting_until": FAR}, {"depends_on": ["gone"]}, {"waiting_decision_owner": "owner"},
    {"project": "sinos"}, {"refs": [], "paths": ["other.py"]}, {"paths": ["held/x.py"]}, {"auto_pickup": False},
])
async def test_a_card_changed_after_the_offer_is_left_out_alone(sqlite_db, canary, on, fields) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, 4)
    await _add(sqlite_db, _card("held", "Office", paths=["held"], status="in_progress", lease_holder="dot",
                                lease_until=FAR), *_family(3))
    offer = await _offer(sqlite_db)
    assert (await _events(sqlite_db, "offer_sent"))["a1"].data[KEY] == [2, 2, 2]
    await _set(sqlite_db, "a2", **fields)
    _, given = await _accept(one, offer)
    assert _keys(given) == ["a1", "a3"] and [task["task_id"] for task in given["tasks"]] == ["a3"]
    assert (await _row(sqlite_db, "a2")).fencing_token == 0


async def test_only_a_card_taken_since_the_offer_is_forgiven(sqlite_db, canary, on) -> None:  # noqa: F811
    """a3 continues work that another session led before the offer, so it stays with that session."""
    one, = await _sessions(sqlite_db, 4)
    await _add(sqlite_db, _card("old", "Office", refs=OTHER_PR, paths=["old.py"]), *_family(4))
    await tasks.claim(room="main", task_id="old", agent="dot", lease_seconds=900)
    await _set(sqlite_db, "a3", refs=[*PR, *OTHER_PR])
    offer = await _offer(sqlite_db)
    assert (await _events(sqlite_db, "offer_sent"))["a1"].data[KEY] == [2, 2, 2]
    await tasks.claim(room="main", task_id="a2", agent="dot", lease_seconds=900)
    assert _keys((await _accept(one, offer))[1]) == ["a1", "a4"]


async def test_an_expired_offer_leaves_everything_free(sqlite_db, canary, on) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, 3)
    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    async with sqlite_db() as s:
        await s.execute(update(OfficeOfferRow).values(expires_at=utc_naive_now() - SECOND))
        assert not await offer_batches.goes_with_another(
            s, await s.get(RoomTaskRow, ("main", "a2")), utc_naive_now())
    with pytest.raises(OfferLost, match="expired"):
        await _accept(one, offer)
    assert await _held(sqlite_db) == []
    assert await live.offer_due(router(), "main", "a2") == 1  # nobody waits for the lost batch


async def test_idle_sessions_are_offered_different_batches_in_one_pass(sqlite_db, canary, on) -> None:  # noqa: F811
    one, two = await _sessions(sqlite_db, 4, 4)
    await _add(sqlite_db, *_family(3), *_family(3, "b", OTHER_PR))
    assert await live.live_pass(router()) == 2
    offers = await _offers(sqlite_db)
    assert [offer.task_id for offer in offers] == ["a1", "b1"]  # the companions wait for the answer
    assert {offer.executor_id for offer in offers} == {one.split("~")[0], two.split("~")[0]}
    holders = {offer.executor_id: offer for offer in offers}
    got = [_keys((await _accept(who, holders[who.split("~")[0]]))[1]) for who in (one, two)]
    assert sorted(got) == [["a1", "a2", "a3"], ["b1", "b2", "b3"]]


async def test_a_batch_leaves_the_cards_offered_to_others(sqlite_db, canary, on) -> None:  # noqa: F811
    """An offered P0 is somebody's next work, so it neither joins this batch nor stops it."""
    named = await _sessions(sqlite_db, 4, 4)
    await _add(sqlite_db, *_family(3))
    offer = await _offer(sqlite_db)
    one, two = _who(offer, *named)
    await _add(sqlite_db, _card("p0", "Office", priority=0, paths=["p0.py"]))
    async with sqlite_db() as s:
        for key in ("p0", "a2"):
            s.add(OfficeOfferRow(offer_id=f"of_{key}", room="main", task_id=key, executor_id=two.split("~")[0], round=1,
                                 offer_epoch=1, state="sent", expires_at=utc_naive_now() + timedelta(minutes=1)))
    assert _keys((await _accept(one, offer))[1]) == ["a1", "a3"]
    assert [o.state for o in await _offers(sqlite_db, executor_id=two.split("~")[0])] == ["sent", "sent"]


async def test_a_free_urgent_card_does_not_stand_behind_the_batch(sqlite_db, canary, on) -> None:  # noqa: F811
    """The dispatcher chose the lead, so a P0 before it in the queue counts as well."""
    one, = await _sessions(sqlite_db, 4)
    await _add(sqlite_db, *_family(3))
    offer = await _offer(sqlite_db)
    await _add(sqlite_db, _card("p0", "Office", priority=0, paths=["p0.py"]))
    assert _keys((await _accept(one, offer))[1]) == ["a1"]


async def test_an_own_offer_of_a_companion_is_closed_with_the_batch(sqlite_db, canary, on) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, 4)
    await _add(sqlite_db, *_family(2))
    offer = await _offer(sqlite_db)
    async with sqlite_db() as s:
        s.add(OfficeOfferRow(offer_id="of_a2", room="main", task_id="a2", executor_id=one.split("~")[0], round=1,
                             offer_epoch=1, state="sent", expires_at=utc_naive_now() + timedelta(minutes=1)))
    await _accept(one, offer)
    (own,) = await _offers(sqlite_db, task_id="a2")
    assert (own.state, own.reason) == ("withdrawn", "accepted")


async def test_a_session_with_work_gets_one_card(sqlite_db, canary, on) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, 4, max_parallel=4)
    await _add(sqlite_db, *_family(2), *_family(2, "b", OTHER_PR))
    offer, other = await _offer(sqlite_db), await _offer(sqlite_db, "b1")
    await _accept(one, offer)
    await _accept(one, other)
    assert await _held(sqlite_db, one) == ["a1", "a2", "b1"]


async def test_an_urgent_relative_has_its_own_offer_at_once(sqlite_db, canary, on) -> None:  # noqa: F811
    await _sessions(sqlite_db, 4, 4)
    await _add(sqlite_db, *_family(3))
    await _offer(sqlite_db)
    await _set(sqlite_db, "a3", priority=0)
    assert await live.offer_due(router(), "main", "a2") == 0
    assert await live.offer_due(router(), "main", "a3") == 1


async def test_a_failed_preview_does_not_cost_the_offer(sqlite_db, canary, on, monkeypatch, caplog) -> None:  # noqa: F811
    async def _broken(*_args):
        raise RuntimeError("secret")

    one, = await _sessions(sqlite_db, 4)
    await _add(sqlite_db, *_family(2))
    monkeypatch.setattr(BatchDelivery, "fill", _broken)
    offer = await _offer(sqlite_db)
    assert "offer without its batch: RuntimeError" in caplog.text and "secret" not in caplog.text
    assert (await _accept(one, offer))[1] is None


@pytest.mark.parametrize("offered", ["Office,sinos", ""])
async def test_batches_do_not_depend_on_how_a_project_hands_out_its_cards(monkeypatch, offered) -> None:
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", offered)
    cards = {name: Card.of(_card("x", name)) for name in ("muai", "Office", "SIM", "sinos")}
    assert [cards[name].area for name in cards] == ["muai", "office", "sim", None]
    assert Card.of(_card("x", "Office", personal=True)).area is None
    # nobody named the files: only the self-pickup leads such cards one after another
    assert [name for name, card in cards.items() if card.in_unknown_group] == ["muai"]


async def test_the_tool_returns_the_manifest(sqlite_db, canary, on, monkeypatch) -> None:  # noqa: F811
    from mcp.server.mcpserver import MCPServer
    from vera_mcp import office_executor_tools as tools

    monkeypatch.setattr(tools, "client_of", lambda ctx: "claude")
    monkeypatch.setenv(tools.ENV, "claude")
    server = MCPServer("offers")
    server.tool()(tools.office_accept)
    one, = await _sessions(sqlite_db, 3)
    await _add(sqlite_db, *_family())
    offer = await _offer(sqlite_db)
    answer = await server.call_tool("office_accept", {
        "instance": one, "offer_id": offer.offer_id, "offer_epoch": offer.offer_epoch, "batch": 2})
    assert all(f'"{key}"' in str(answer) for key in ("a1", "a2", "cards", "fencing_token")) and '"a3"' not in str(answer)


class _Clock:
    """The rounds are counted from the creation of a card, so a test moves the time itself."""

    def __init__(self, monkeypatch):
        from vera_shared.office.dispatch import offers_repo

        self.now = utc_naive_now()
        for module in (live, offer_batches, offers_repo):
            if hasattr(module, "utc_naive_now"):
                monkeypatch.setattr(module, "utc_naive_now", lambda: self.now)


async def test_companions_get_their_own_rounds_when_nobody_answers(sqlite_db, canary, on, monkeypatch) -> None:  # noqa: F811
    """60 seconds, two silent sessions. Nothing is kept in memory, so a restart between two passes changes nothing."""
    await _sessions(sqlite_db, 4, 4)
    clock = _Clock(monkeypatch)
    await _add(sqlite_db, *_family(4, created_at=clock.now))
    for _ in range(61):
        await live.live_pass(router())
        clock.now += SECOND
    rounds = {}
    for offer in await _offers(sqlite_db):
        rounds.setdefault(offer.task_id, []).append(offer.round)
    assert {key: sorted(found) for key, found in rounds.items()} == {
        "a1": [1, 2, 3, 4], "a2": [2, 3, 4], "a3": [2, 3, 4], "a4": [2, 3, 4]}


async def test_offered_cards_without_files_do_not_wait_for_each_other(sqlite_db, canary, on) -> None:  # noqa: F811
    named = await _sessions(sqlite_db, 4, 4)
    await _add(sqlite_db, *(_card(key, "Office", created_at=utc_naive_now() - SECOND) for key in ("a1", "b1")))
    assert await live.live_pass(router()) == 2
    for offer in await _offers(sqlite_db):
        one, _ = _who(offer, *named)
        assert (await _accept(one, offer))[1] is None
        assert await _held(sqlite_db, one) == [offer.task_id]


async def test_offered_related_cards_without_files_go_together_one_by_one(sqlite_db, canary, on) -> None:  # noqa: F811
    one, = await _sessions(sqlite_db, 4)
    await _add(sqlite_db, *_family(2, paths=[]))
    batch = (await _accept(one, await _offer(sqlite_db)))[1]
    assert [(card["task_id"], card["after"]) for card in batch["cards"]] == [("a1", []), ("a2", ["a1"])]


async def test_the_manifest_belongs_to_the_lease_that_was_accepted(sqlite_db, canary, on) -> None:  # noqa: F811
    """A late reader must not get the numbers of the next lease of the card, not even its own next lease."""
    named = await _sessions(sqlite_db, 4, 4)
    await _add(sqlite_db, *_family(2))
    offer = await _offer(sqlite_db)
    one, two = _who(offer, *named)
    got, _ = await _accept(one, offer)
    for key in ("a1", "a2"):
        await _give_back(sqlite_db, one, key)
    assert _keys((await _ask(two))["batch"]) == ["a1", "a2"]
    assert await accepted_batch(offer.offer_id, got) is None


@pytest.mark.parametrize("broken", ["capacity", "picker", "_announced"])
async def test_a_failed_plan_leaves_the_lead_accepted(sqlite_db, canary, on, monkeypatch, caplog, broken) -> None:  # noqa: F811
    async def _broken(*_args, **_kwargs):
        raise RuntimeError("secret")

    one, = await _sessions(sqlite_db, 4)
    await _add(sqlite_db, *_family(3))
    offer = await _offer(sqlite_db)
    monkeypatch.setattr(offer_batches, broken, _broken)
    got, given = await _accept(one, offer)
    assert got.task_id == "a1" and given is None and await _held(sqlite_db) == ["a1"]
    assert "offer without its batch: RuntimeError" in caplog.text and "secret" not in caplog.text


async def test_a_failure_among_companions_takes_back_all_of_them(sqlite_db, canary, on, monkeypatch) -> None:  # noqa: F811
    fill = BatchDelivery.fill

    async def _late(self, *args):
        assert len(await fill(self, *args)) == 3
        raise RuntimeError

    one, = await _sessions(sqlite_db, 4)
    await _add(sqlite_db, *_family(3))
    offer = await _offer(sqlite_db)
    monkeypatch.setattr(BatchDelivery, "fill", _late)
    first = await _accept(one, offer)
    assert _keys(first[1]) == ["a1"] == await _held(sqlite_db) == list(await _events(sqlite_db))
    assert (await _row(sqlite_db, "a2")).fencing_token == 0 and await _accept(one, offer) == first


@pytest.mark.parametrize("mode", ["", "on"])
async def test_a_visit_reads_its_instance_once(sqlite_db, canary, monkeypatch, mode) -> None:  # noqa: F811
    from sqlalchemy import event
    from vera_shared.db import engine as engine_module
    from vera_shared.room.visit import Visit

    one, = await _sessions(sqlite_db, None)
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    seen = []

    def _count(*args):
        seen.append(args[2])

    engine = engine_module._engine.sync_engine
    event.listen(engine, "before_cursor_execute", _count)
    try:
        async with engine_module.get_session() as s:
            await Visit("main", "claude", one, None).check(s)
        check = len(seen)
        seen.clear()
        monkeypatch.setattr("vera_shared.room.task_queue.next_task", _nothing)
        assert (await _ask(one))["action"] == "wait"
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert len(seen) == check  # the number of the session costs no query of its own


async def _nothing(**_kwargs):
    return None
