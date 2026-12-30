"""The subscription of a session decides whether it gets a card and how many. The locks: the PostgreSQL tests."""
from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import event, func, select, update
from test_office_batch_delivery import _ask, _ids
from test_office_batch_queue import PR, _add, coder  # noqa: F401
from test_office_self_pickup import _card, _join
from vera_shared.db import engine as engine_module
from vera_shared.db.models_office_registry import (
    OfficeExecutorReportRow,
    OfficeExecutorRow,
)
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import batch_quota
from vera_shared.office.batch_delivery import MAX_CARDS, batch_limit
from vera_shared.office.batch_quota import UNKNOWN, Left, cards_left
from vera_shared.office.executors.broker_account_store import ACCOUNT_KEY
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow
from vera_shared.office.registry import passport
from vera_shared.room import tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.task_queue import next_task
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MAIL = "One@Example.invalid"
MARK = "a1" * 8


@pytest.fixture(autouse=True)
def switched_on(monkeypatch):
    monkeypatch.setenv("OFFICE_PM_BATCHES", "on")
    monkeypatch.setenv("OFFICE_BROKER_AUTOSCALE", "on")


def _at(**delta):
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


def _windows(used=20.0, week=10.0, *, ago=1, label="5-hour limit", week_label="week"):
    return [{"window": label, "percent_used": used, "resets_at": _at(hours=2), "measured_at": _at(minutes=-ago)},
            {"window": week_label, "percent_used": week, "resets_at": _at(days=3), "measured_at": _at(minutes=-ago)}]


async def _report(handle, limits=None, *, mail=MAIL, provider="anthropic", plan="Max", source="get_usage", agent="dot"):
    await passport.office_report(agent, handle, passport.UsageReport(
        passport.Profile(plan=plan, account_label=mail, account_provider=provider if mail else None),
        _windows() if limits is None else limits, source), room_only=True)
    return handle


async def _left(db, handle, first="a1"):
    async with db() as s:
        return await cards_left(s, handle.split("~")[0], ("main", first))


def _held(key, handle, holder="dot", **fields):
    return _card(key, **{"status": "in_progress", "lease_holder": holder,
                         "holder_instance": handle and handle.split("~")[0], "holder_epoch": handle and 1,
                         "lease_until": utc_naive_now() + timedelta(hours=1)} | fields)


def _family(count=5):
    return [_card(f"a{n}", refs=PR, paths=[f"a{n}.py"]) for n in range(1, count + 1)]


@pytest.mark.parametrize(("used", "week", "left"), [
    (0, 0, 9), (50, 10, 4), (60, 10, 3), (65.1, 10, 2), (85, 10, 1), (86, 10, 0), (90, 10, 0), (100, 100, 0),
    (0, 89, 3), (0, 93, 1), (0, 94, 0)])
async def test_a_twentieth_of_each_window_stays(sqlite_db, used, week, left) -> None:
    one = await _report(await _join("One"), _windows(used, week))
    assert await _left(sqlite_db, one) == Left(left, "reserve")


async def test_a_card_dearer_than_all_that_is_left_is_not_given(sqlite_db, monkeypatch) -> None:
    monkeypatch.setenv("OFFICE_BROKER_RUN_QUOTA", "5h:96")
    assert await _left(sqlite_db, await _report(await _join("One"), _windows(0, 0))) == Left(0, "reserve")


async def test_the_limit_is_the_smallest_of_three() -> None:
    assert [batch_limit(*pair) for pair in ((4, 9), (4, 2), (2, 3), (100, 100), (4, 0))] == [4, 2, 2, MAX_CARDS, 1]


def _with(**fields):
    return [window | fields for window in _windows()]


def _twice(windows):
    return [*windows, windows[0] | {"window": "5h", "percent_used": 70}]


@pytest.mark.parametrize(("limits", "fields"), [
    (list, {}), (lambda: _windows()[:1], {}), (lambda: _windows()[1:], {}), (lambda: _windows(ago=31), {}),
    (lambda: _windows(ago=-6), {}), (lambda: _windows(None), {}), (lambda: _windows(101), {}),
    (lambda: _with(measured_at=None), {}), (lambda: _with(resets_at=None), {}),
    (lambda: _with(resets_at=_at(minutes=-1)), {}), (lambda: _twice(_windows()), {}), (lambda: ["junk"], {}),
    (_windows, {"mail": None}), (_windows, {"provider": None}), (_windows, {"provider": "other"}),
    (_windows, {"source": "unknown"}), (_windows, {"source": "broker_spend"}),
], ids=["none", "no-week", "no-5h", "stale", "future", "no-percent", "above-100", "no-time", "no-reset", "reset-passed",
        "contradiction", "junk", "no-address", "no-provider", "other-provider", "no-source", "wrong-source"])
async def test_what_is_not_known_for_sure_is_unknown(sqlite_db, limits, fields) -> None:
    one, limits = await _join("One"), limits()
    try:
        await _report(one, limits, **fields)
    except (AttributeError, TypeError):  # the tool refuses such a report itself, an old row may have it
        await _report(one)
        async with sqlite_db() as s:
            await s.execute(update(OfficeExecutorRow).values(limits=limits))
    assert await _left(sqlite_db, one) == UNKNOWN


async def test_a_session_without_a_passport_or_with_an_old_one_is_unknown(sqlite_db) -> None:
    one = await _join("One")
    assert await _left(sqlite_db, one) == UNKNOWN
    await _report(one)
    assert (await _left(sqlite_db, one)).cards == 7
    async with sqlite_db() as s:  # another program may have come back under this number
        await s.execute(update(RoomLeaseInstanceRow).values(epoch=RoomLeaseInstanceRow.epoch + 1))
    assert await _left(sqlite_db, one) == UNKNOWN


@pytest.mark.parametrize(("provider", "cards"), [("openai", 4), ("anthropic", None)])
async def test_codex_has_a_weekly_limit_only(sqlite_db, provider, cards) -> None:
    one = await _report(await _join("One"), _windows(0, 87)[1:], provider=provider)
    assert await _left(sqlite_db, one) == (UNKNOWN if cards is None else Left(cards, "reserve"))


async def test_a_window_of_one_model_counts_as_the_week(sqlite_db) -> None:
    extra = {"window": "week_fable", "percent_used": 91}
    one = await _report(await _join("One"), [*_windows(0, 5, week_label="Weekly · all models"), extra])
    assert (await _left(sqlite_db, one)).cards == 2


async def test_sessions_of_one_subscription_share_its_windows_and_cards(sqlite_db) -> None:
    one, two = await _join("One"), await _join("Two")
    await _report(one, _windows(20))
    await _report(two, _windows(40, ago=2), mail=MAIL.lower(), provider="Claude")
    assert [(await _left(sqlite_db, who)).cards for who in (one, two)] == [5, 5]
    await _add(sqlite_db, _held("b1", two), _held("lapsed", one, lease_until=utc_naive_now() - timedelta(seconds=30)),
               _held("long-ago", two, lease_until=utc_naive_now() - timedelta(minutes=9)))
    assert (await _left(sqlite_db, one)).cards == (await _left(sqlite_db, two)).cards == 3


async def _work(key, handle, status, agent="dot"):
    """The real way of a card: taken by number and given back."""
    from vera_shared.room import task_lifecycle, task_take

    card = await task_take.claim(room="main", task_id=key, agent=agent, lease_seconds=600, instance=handle)
    if status:
        await task_lifecycle.release(room="main", task_id=key, agent=agent, instance=handle, status=status,
                                     fencing_token=card["fencing_token"])
    return card["fencing_token"]


async def _measured_earlier(db):
    """The journal of SQLite keeps whole seconds, so the measurement is a minute old in `_windows`."""
    async with db() as s:
        await s.execute(update(RoomTaskEventRow).values(at=utc_naive_now() - timedelta(minutes=5)))


@pytest.mark.parametrize("status", ["done", "open", "blocked"])
async def test_a_card_given_back_since_the_measurement_is_counted(sqlite_db, status) -> None:
    one = await _report(await _join("One"), _windows(50))
    await _add(sqlite_db, *[_card(f"w{n}") for n in range(3)])
    assert (await _left(sqlite_db, one)).cards == 4
    for n in range(3):
        await _work(f"w{n}", one, status)
    assert await _left(sqlite_db, one, "zz") == Left(1, "reserve")
    await _measured_earlier(sqlite_db)
    assert (await _left(sqlite_db, one, "zz")).cards == 4


async def test_a_cancelled_card_is_counted_if_somebody_worked_on_it(sqlite_db) -> None:
    from vera_shared.room import task_cancel

    one = await _report(await _join("One"), _windows(50))
    await _add(sqlite_db, _card("w1"), _card("w2"))
    tokens = [await _work("w1", one, None), await _work("w2", one, "open")]
    await _measured_earlier(sqlite_db)
    for key, agent, token in zip(("w1", "w2"), ("dot", "dima"), tokens, strict=True):
        await task_cancel.cancel(room="main", task_id=key, agent=agent, fencing_token=token, reason="no need")
    assert (await _left(sqlite_db, one)).cards == 3  # w2 had been back in the queue


async def test_the_work_of_the_one_before_is_counted_too(sqlite_db) -> None:
    one, other = await _report(await _join("One"), _windows(50)), await _report(
        await _join("Other"), provider="openai")
    await _add(sqlite_db, _card("w1"))
    await _work("w1", one, "open")
    await _work("w1", other, None)
    assert (await _left(sqlite_db, one, "zz")).cards == 3


async def test_a_card_of_a_resumed_session_is_not_taken_for_another_subscription(sqlite_db) -> None:
    """Its passport is of the time before: whose subscription it has now nobody knows."""
    one, other = await _report(await _join("One"), _windows(70)), await _report(
        await _join("Other"), provider="openai")
    await _add(sqlite_db, _held("b1", other), _held("b2", other))
    assert (await _left(sqlite_db, one)).cards == 2
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(holder_epoch=2))
    assert await _left(sqlite_db, one) == UNKNOWN


async def test_one_address_with_two_plans_is_ambiguous(sqlite_db) -> None:
    one, two = await _report(await _join("One")), await _report(await _join("Two"), plan="Team")
    assert await _left(sqlite_db, one) == await _left(sqlite_db, two) == UNKNOWN
    async with sqlite_db() as s:  # the plan of an old passport is history
        await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == two.split("~")[0]).values(
            limits_measured_at=utc_naive_now() - timedelta(minutes=31)))
    assert (await _left(sqlite_db, one)).cards == 7


async def test_one_address_at_two_providers_is_two_subscriptions(sqlite_db) -> None:
    one = await _report(await _join("One"), _windows(20))
    two = await _report(await _join("Two"), _windows(70), provider="openai")
    await _add(sqlite_db, _held("b1", two))
    assert [(await _left(sqlite_db, who)).cards for who in (one, two)] == [7, 1]


@pytest.mark.parametrize("who", ["silent", "no instance"])
async def test_whoever_may_spend_the_same_subscription_is_in_the_numbers(sqlite_db, who) -> None:
    one, other = await _report(await _join("One"), _windows(60)), await _join("Other")
    holder = (None, "codex") if who == "no instance" else (other,)
    await _add(sqlite_db, _held("b1", *holder))
    assert await _left(sqlite_db, one) == Left(2, "reserve")
    await _add(sqlite_db, _held("b2", *holder), _held("b3", *holder))
    assert await _left(sqlite_db, one) == UNKNOWN


async def test_another_address_of_the_provider_is_another_subscription(sqlite_db) -> None:
    one = await _report(await _join("One"), _windows(60))
    other = await _report(await _join("Other"), _windows(95), mail="other@example.invalid")
    await _add(sqlite_db, _held("b1", other), _held("b2", other), _held("b3", other))
    assert await _left(sqlite_db, one) == Left(3, "reserve")


def _broker_account(name, used, mark=MARK, ago=1):
    windows = tuple(BrokerQuotaWindow(w["window"], w["percent_used"], w["resets_at"], w["measured_at"])
                    for w in _windows(used, label="5h", ago=ago))
    return asdict(BrokerAccount(name, quota_windows=windows, fingerprint=mark))


async def _servers(db, second=MARK, answered=0, used=40.0, ago=1):
    """Two names of one Claude subscription, as in production, unless the second mark differs."""
    found = []
    for principal, name, mark in (("broker-claude", "owner", MARK), ("broker-claude2", "claude-2", second)):
        handle = (await register_instance(principal=principal))["instance"]
        async with db() as s:
            row = await s.get(RoomLeaseInstanceRow, handle.split("~")[0])
            row.client_info = {ACCOUNT_KEY: {
                "epoch": row.epoch, "login": ["claude", name], "answered_at": _at(seconds=-answered),
                "account": _broker_account(name, used, mark, ago)}}
            s.add(OfficeExecutorRow(executor_id=row.instance_id, principal=principal, machine="",
                                    runtime="aibroker-claude", epoch=row.epoch))
        found.append(handle)
    return found


async def test_two_names_of_one_subscription_are_counted_once(sqlite_db) -> None:
    one, two = await _servers(sqlite_db)
    assert [await _left(sqlite_db, who) for who in (one, two)] == [Left(5, "reserve")] * 2
    await _add(sqlite_db, _held("a1", one, "broker-claude"), _held("b1", two, "broker-claude2"))
    assert (await _left(sqlite_db, one)).cards == (await _left(sqlite_db, two, "b1")).cards == 4


async def test_another_mark_is_another_subscription(sqlite_db) -> None:
    one, two = await _servers(sqlite_db, "b2" * 8)
    await _add(sqlite_db, _held("b1", two, "broker-claude2"))
    assert (await _left(sqlite_db, one)).cards == 5


async def _mark(db, key, state, principal="broker-claude", **run):
    async with db() as s:
        s.add(RoomTaskEventRow(room="main", task_id=key, kind="progress", agent=principal, fencing_token=1,
                               at=utc_naive_now(), data={"broker_run": {"state": state, "key": key, **run}}))


async def test_a_run_whose_lease_is_over_still_spends(sqlite_db) -> None:
    one, two = await _servers(sqlite_db)
    await _add(sqlite_db, _card("b1"), _card("b2", status="done"))
    await _mark(sqlite_db, "b1", "submitted", run_id=1)
    await _mark(sqlite_db, "b2", "settled", run_id=2)
    async with sqlite_db() as s:
        s.add(RoomTaskEventRow(room="main", task_id="b2", kind="released", agent="broker-claude", fencing_token=1))
    session = await _report(await _join("One"), _windows(40))
    assert [(await _left(sqlite_db, who, "zz")).cards for who in (one, two, session)] == [3, 3, 5]


async def test_a_run_that_is_at_the_broker_is_finished_without_room(sqlite_db, monkeypatch) -> None:
    one, _ = await _servers(sqlite_db, used=95.0)
    await _add(sqlite_db, _card("b1"), _card("b2"))
    await _mark(sqlite_db, "b1", "submitted", run_id=1)
    await _mark(sqlite_db, "b2", "submitted")  # the broker may have never got it
    assert [(await _left(sqlite_db, one, key)).cards for key in ("b1", "b2", "zz")] == [1, 0, 0]
    gate, count, counted = batch_quota.Gate(one.split("~")[0]), batch_quota.cards_left, []

    async def _look(s, me, card):
        counted.append(card[1])
        return await count(s, me, card)

    monkeypatch.setattr(batch_quota, "cards_left", _look)
    async with sqlite_db() as s:
        assert [await gate.opens(s, ("main", key)) for key in ("zz", "b1", "b2")] == [False, True, False]
    assert counted == ["zz"]  # the rest of the queue is not counted again


async def test_the_gate_asks_once_whether_a_low_rest_stops_the_instance(sqlite_db, monkeypatch) -> None:
    one, ask, asked = await _join("One"), batch_quota.stops, []

    async def _look(s, me):
        asked.append(me)
        return await ask(s, me)

    monkeypatch.setattr(batch_quota, "stops", _look)
    gate = batch_quota.Gate(one.split("~")[0])
    async with sqlite_db() as s:
        assert [await gate.opens(s, ("main", key)) for key in ("b1", "b2", "b3")] == [True] * 3
    assert len(asked) == 1


@pytest.mark.parametrize(("by", "cards"), [("broker-claude", 1), ("broker-claude-2", 0), ("dot", 0)])
async def test_a_run_is_finished_only_by_its_own_executor_and_lease(sqlite_db, by, cards) -> None:
    one, two = await _servers(sqlite_db, used=95.0)
    await _add(sqlite_db, _card("b1"))
    await _mark(sqlite_db, "b1", "submitted", run_id=1)
    assert (await _left(sqlite_db, two, "b1")).cards == 0  # not its run
    async with sqlite_db() as s:
        s.add(RoomTaskEventRow(room="main", task_id="b1", kind="claimed", agent=by, fencing_token=2))
    assert (await _left(sqlite_db, one, "b1")).cards == cards


async def test_a_report_with_another_offset_means_the_same_moment(sqlite_db) -> None:
    """A card given back three minutes ago, after a measurement that names the time of Hanoi."""
    limits = _windows(50, ago=10)
    for one in limits:
        one["measured_at"] = datetime.fromisoformat(one["measured_at"]).astimezone(timezone(timedelta(hours=7))).isoformat()
    one = await _report(await _join("One"), limits)
    await _add(sqlite_db, _held("b1", one, lease_until=utc_naive_now() - timedelta(minutes=3)))
    assert (await _left(sqlite_db, one)).cards == 3


async def test_a_card_whose_lease_ran_out_since_the_measurement_is_counted(sqlite_db) -> None:
    """The watchdog has freed the card, nobody holds it, and only the journal knows who worked on it."""
    one, now = await _report(await _join("One"), _windows(50, ago=10)), utc_naive_now()
    await _add(sqlite_db, _card("b1", fencing_token=1), *(RoomTaskEventRow(
        room="main", task_id="b1", kind=kind, agent=agent, fencing_token=1, at=now - timedelta(minutes=ago),
        data={"instance_id": one.split("~")[0], "epoch": 1}) for kind, agent, ago in (
            ("claimed", "dot", 60), ("lease_expired", "watchdog", 3))))
    assert (await _left(sqlite_db, one)).cards == 3


@pytest.mark.parametrize(("ended", "left"), [(None, 3), ("before", 4), ("after", 3)])
async def test_a_lease_that_ended_in_silence_before_the_next_holder(sqlite_db, ended, left) -> None:
    """One lost the card without a word and a session of another provider took it."""
    one = await _report(await _join("One"), _windows(50, ago=10))
    other = await _report(await _join("Two"), provider="openai")
    await _add(sqlite_db, _held("b1", other, fencing_token=2))
    now = utc_naive_now()
    async with sqlite_db() as s:
        for fence, handle, ago in ((1, one, 60), (2, other, 2)):
            s.add(RoomTaskEventRow(room="main", task_id="b1", kind="claimed", agent="dot", fencing_token=fence,
                                   at=now - timedelta(minutes=ago), data={"instance_id": handle.split("~")[0], "epoch": 1}))
        if ended:
            s.add(RoomTaskEventRow(room="main", task_id="b1", kind="lease_expired", agent="watchdog", fencing_token=1,
                                   at=now - timedelta(minutes=30 if ended == "before" else 5)))
    assert (await _left(sqlite_db, one)).cards == left


@pytest.mark.parametrize("case", ["old", "no mark"])
async def test_a_server_executor_without_a_fresh_answer_is_unknown(sqlite_db, case) -> None:
    _, two = await _servers(sqlite_db, None if case == "no mark" else MARK, 61 if case == "old" else 0)
    session = await _report(await _join("One"))
    assert await _left(sqlite_db, two) == UNKNOWN
    assert (await _left(sqlite_db, session)).cards == 7  # its own subscription is known


async def test_an_executor_of_the_broker_that_never_answered_does_not_touch_the_sessions(sqlite_db) -> None:
    handle = (await register_instance(principal="broker-claude"))["instance"]
    async with sqlite_db() as s:
        s.add(OfficeExecutorRow(executor_id=handle.split("~")[0], principal="broker-claude", machine="",
                                runtime="aibroker-claude", epoch=1))
    one, other = await _report(await _join("One")), await _report(await _join("Two"), provider="openai")
    assert await _left(sqlite_db, handle) == UNKNOWN
    assert (await _left(sqlite_db, one)).cards == (await _left(sqlite_db, other)).cards == 7


async def test_a_run_of_the_broker_spends_nothing_of_a_session(sqlite_db) -> None:
    one = await _report(await _join("One"), _windows(60))
    await _add(sqlite_db, *[_held(f"b{n}", None, "broker-gone") for n in range(3)])
    assert (await _left(sqlite_db, one)).cards == 3


async def test_the_broker_and_a_session_of_one_provider_are_two_subscriptions(sqlite_db) -> None:
    """The owner, 29.12: these are different Claudes. The weekly limit of the one at the Broker is spent."""
    server, _ = await _servers(sqlite_db, used=100.0)
    one = await _report(await _join("One"))
    await _add(sqlite_db, *[_held(f"b{n}", server, "broker-claude") for n in range(5)])
    assert await _left(sqlite_db, server) == Left(0, "reserve")
    assert await _left(sqlite_db, one) == Left(7, "reserve")


@pytest.mark.parametrize("named", [True, False])
async def test_the_cards_of_sessions_do_not_count_for_the_broker(sqlite_db, named) -> None:
    server, _ = await _servers(sqlite_db, used=70.0)
    one = await _join("One")
    if named:
        await _report(one, _windows(100))
    await _add(sqlite_db, *[_held(f"b{n}", one) for n in range(4)])
    assert await _left(sqlite_db, server) == Left(2, "reserve")


@pytest.mark.parametrize(("used", "keys", "word"), [
    (20, ["a1", "a2", "a3", "a4"], None), (70, ["a1", "a2"], "reserve")])
async def test_the_answer_says_why_the_batch_is_small(sqlite_db, caplog, used, keys, word) -> None:
    await _add(sqlite_db, *_family())
    one = await _report(await _join("One"), _windows(used))
    with caplog.at_level(logging.INFO):
        result = await _ask(one)
    assert _ids(result) == keys and result["batch"].get("limited") == word
    assert (f"limited to {len(keys)}: {word}" in caplog.text) == bool(word)
    assert not any(secret in caplog.text + str(result["batch"]) for secret in ("xample.invalid", "one@", "One@"))


@pytest.mark.parametrize("batch", [None, 3])
async def test_at_the_reserve_a_session_gets_cards_one_by_one(sqlite_db, batch) -> None:
    await _add(sqlite_db, *_family())
    result = await _ask(await _report(await _join("One"), _windows(86)), batch)
    assert (result["action"], result["task"]["task_id"]) == ("claimed", "a1")
    async with sqlite_db() as s:
        assert await s.scalar(select(func.count()).select_from(RoomTaskRow).where(
            RoomTaskRow.status == "in_progress")) == 1


@pytest.mark.parametrize("known", [True, False])
async def test_a_second_card_on_the_side_is_given_at_any_rest(sqlite_db, known) -> None:
    await _add(sqlite_db, *_family())
    one, why = await _report(await _join("One"), _windows(86)) if known else None, {}
    asked = {"room": "main", "agent": "dot", "project": None, "lease_seconds": 60, "session": None, "account": None}
    assert (await next_task(**asked, instance=one, held_back=why))["task_id"] == "a1" and "limited" not in why


@pytest.mark.parametrize("fresh", [True, False])
async def test_the_gate_stops_only_a_server_executor(sqlite_db, fresh) -> None:
    server, _ = await _servers(sqlite_db, used=95.0, answered=0 if fresh else 61)
    one = await _report(await _join("One"), _windows(95))
    await _add(sqlite_db, _card("a1"))
    async with sqlite_db() as s:
        opened = [await batch_quota.Gate(who.split("~")[0]).opens(s, ("main", "a1")) for who in (server, one)]
    assert opened == [False, True]


@pytest.mark.parametrize(("used", "opens"), [(40.0, True), (95.0, False), (100.0, False)])
async def test_an_old_measurement_does_not_close_the_queue_for_a_server_executor(sqlite_db, used, opens) -> None:
    """29.12.2026: a card waited 312 s with free slots because the Broker had not measured for half an hour."""
    server, _ = await _servers(sqlite_db, used=used, ago=45)
    await _add(sqlite_db, _card("a1"), *[_card(f"b{n}") for n in range(9)])
    for n in range(9):  # more runs since then than the old rest would carry by the estimate
        await _mark(sqlite_db, f"b{n}", "submitted", run_id=n + 1)
    async with sqlite_db() as s:
        assert await batch_quota.Gate(server.split("~")[0]).opens(s, ("main", "a1")) is opens
        assert await batch_quota.share_left(s, server.split("~")[0], ("main", "a1")) is None
    assert await batch_quota.room_for_new_run(server.split("~")[0], ("main", "a1")) is opens


@pytest.mark.parametrize(("week", "opens"), [(92.0, False), (89.0, True)])
async def test_an_old_window_does_not_free_the_reservations_of_a_fresh_one(sqlite_db, week, opens) -> None:
    server, _ = await _servers(sqlite_db)
    old, fresh = _broker_account("owner", 0.0, ago=45), _broker_account("owner", 0.0)
    fresh["quota_windows"] = [old["quota_windows"][0], fresh["quota_windows"][1] | {"percent_used": week}]
    async with sqlite_db() as s:
        row = await s.get(RoomLeaseInstanceRow, server.split("~")[0])
        row.client_info = {ACCOUNT_KEY: row.client_info[ACCOUNT_KEY] | {"account": fresh}}
    await _add(sqlite_db, _card("a1"), _card("b1"), _card("b2"))
    for n in (1, 2):
        await _mark(sqlite_db, f"b{n}", "submitted", run_id=n)
    async with sqlite_db() as s:
        assert await batch_quota.Gate(server.split("~")[0]).opens(s, ("main", "a1")) is opens


@pytest.mark.parametrize(("reason", "opens"), [
    ("not_measured", True), ("provider_no_data", True), ("login_unconfirmed", False), (None, False)])
async def test_a_login_in_order_is_enough_until_the_first_measurement(sqlite_db, reason, opens) -> None:
    """The week was reset, and the Broker has not measured the new one yet: the rest is full."""
    server, _ = await _servers(sqlite_db)
    async with sqlite_db() as s:
        row = await s.get(RoomLeaseInstanceRow, server.split("~")[0])
        kept = row.client_info[ACCOUNT_KEY]
        row.client_info = {ACCOUNT_KEY: kept | {"account": asdict(BrokerAccount("owner", quota_unknown=reason))}}
    assert (await _left(sqlite_db, server)).cards == int(opens)
    async with sqlite_db() as s:
        assert await batch_quota.Gate(server.split("~")[0]).opens(s, ("main", "a1")) is opens
        assert await batch_quota.share_left(s, server.split("~")[0], ("main", "a1")) is None


def _spoiled(case):
    limits = _windows(95, ago=31) if case == "old report" else _windows(95)
    if case == "window is over":
        limits[0]["resets_at"] = _at(minutes=-1)
    return limits


@pytest.mark.parametrize("case", ["no passport", "old report", "window is over", "own words", "two plans"])
async def test_without_proof_a_session_still_gets_a_card(sqlite_db, case) -> None:
    await _add(sqlite_db, *_family())
    one = await _join("One")
    if case != "no passport":
        await _report(one, _spoiled(case), source="unknown" if case == "own words" else "get_usage")
    if case == "two plans":
        await _report(await _join("Two"), _windows(0), plan="Team")
    assert (await _ask(one, None))["task"]["task_id"] == "a1"


@pytest.mark.parametrize("mode", ["", "shadow"])
async def test_nothing_is_read_unless_the_batches_are_on(sqlite_db, monkeypatch, mode) -> None:
    from vera_shared.office.executors import broker_reservations

    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    monkeypatch.setattr(batch_quota, "cards_left", None)
    monkeypatch.setattr(broker_reservations, "_lock", None)
    await _add(sqlite_db, *_family())
    assert (await _ask(await _report(await _join("One"), _windows(100))))["action"] == "claimed"


async def test_a_failure_of_the_count_does_not_stop_a_session_and_says_no_more(sqlite_db, monkeypatch, caplog) -> None:
    async def _broken(*_args):
        raise RuntimeError(MAIL)

    monkeypatch.setattr(batch_quota, "_own_report", _broken)
    await _add(sqlite_db, *_family())
    result = await _ask(await _report(await _join("One")))
    assert result["task"]["task_id"] == "a1"
    assert "card without its quota: RuntimeError" in caplog.text and MAIL not in caplog.text


async def test_the_look_only_reads(sqlite_db) -> None:
    one, said = await _report(await _join("One")), []
    await _add(sqlite_db, _held("b1", one))
    engine = engine_module._engine.sync_engine

    def _note(*args):
        said.append(args[2].split()[0])

    event.listen(engine, "before_cursor_execute", _note)
    try:
        await _left(sqlite_db, one)
    finally:
        event.remove(engine, "before_cursor_execute", _note)
    assert set(said) <= {"SELECT", "SAVEPOINT", "RELEASE"} and said.count("SELECT") <= 12
    async with sqlite_db() as s:
        assert (await s.get(RoomTaskRow, ("main", "b1"))).lease_holder == "dot"


async def _received_earlier(db, **ago):
    """The journal of SQLite keeps whole seconds."""
    async with db() as s:
        await s.execute(update(OfficeExecutorReportRow).values(at=utc_naive_now() - timedelta(**ago or {"seconds": 2})))


@pytest.mark.parametrize("status", [None, "done"])
@pytest.mark.parametrize("ahead", [1, 4])
async def test_a_clock_that_is_ahead_does_not_hide_a_card(sqlite_db, ahead, status) -> None:
    one, two = [await _report(await _join(name), _windows(80, ago=-ahead)) for name in ("One", "Two")]
    await _received_earlier(sqlite_db)
    await _add(sqlite_db, _card("a1"), _card("a2"))
    async with sqlite_db() as s:
        await s.execute(update(RoomTaskRow).values(paths=[]))
    assert (await _left(sqlite_db, two)).cards == 1
    token = (await tasks.claim(room="main", task_id="a1", agent="dot", lease_seconds=30, instance=one))["fencing_token"]
    if status:
        await tasks.release(room="main", task_id="a1", agent="dot", fencing_token=token, status=status, instance=one)
    assert await _left(sqlite_db, two, "a2") == Left(0, "reserve")


async def test_a_clock_too_far_ahead_is_not_believed_later_either(sqlite_db) -> None:
    one = await _report(await _join("One"), _windows(20, ago=-4))
    await _received_earlier(sqlite_db, minutes=2)  # it was six minutes ahead then
    assert await _left(sqlite_db, one) == UNKNOWN


async def _run_is_over(db, **ago):
    """A run of the broker that has ended. A measurement received before that does not show it."""
    await _add(db, _card("b1", status="done"))
    await _mark(db, "b1", "settled", run_id=2)
    async with db() as s:
        s.add(RoomTaskEventRow(room="main", task_id="b1", kind="released", agent="broker-claude", fencing_token=1))
        await s.flush()
        await s.execute(update(RoomTaskEventRow).where(RoomTaskEventRow.task_id == "b1").values(
            at=utc_naive_now() - timedelta(**ago)))


async def test_a_clock_of_the_broker_that_is_ahead_does_not_hide_a_card(sqlite_db, monkeypatch) -> None:
    normal = _windows
    monkeypatch.setitem(globals(), "_windows", lambda *a, **k: normal(*a, **{**k, "ago": -4}))
    one, two = await _servers(sqlite_db, used=80.0, answered=5)
    monkeypatch.setitem(globals(), "_windows", normal)
    await _run_is_over(sqlite_db)
    assert [await _left(sqlite_db, who) for who in (one, two)] == [Left(0, "reserve")] * 2


async def test_a_repeated_report_of_the_same_measurement_is_no_newer(sqlite_db) -> None:
    """The second report has the same time of measurement and must not hide the card given between the two."""
    one, two = await _join("One"), await _join("Two")
    limits = _windows(80, ago=-4)
    await _report(two, limits)
    await _received_earlier(sqlite_db, minutes=2)
    assert await _left(sqlite_db, two) == UNKNOWN  # six minutes ahead at first, the repeat changes nothing
    await _report(two, limits)
    assert await _left(sqlite_db, two) == UNKNOWN
    limits = _windows(80, ago=-2)
    await _report(two, limits)
    await _received_earlier(sqlite_db, minutes=2)
    await _report(one, _windows(80, ago=3))
    await _add(sqlite_db, _held("b1", one, lease_until=utc_naive_now() - timedelta(seconds=60)))
    assert await _left(sqlite_db, two) == Left(0, "reserve")
    await _report(two, limits)
    assert await _left(sqlite_db, two) == Left(0, "reserve")


async def test_a_new_registration_with_the_same_measurement_is_no_newer(sqlite_db) -> None:
    """The session came back under another name: the card given since its measurement stays counted."""
    one, two = await _join("One"), await _join("Two")
    limits = _windows(80, ago=-2)
    await _report(two, limits)
    await _received_earlier(sqlite_db, minutes=2)
    await _report(one, _windows(80, ago=3))
    await _add(sqlite_db, _held("b1", one, lease_until=utc_naive_now() - timedelta(seconds=60)))
    assert await _left(sqlite_db, two) == Left(0, "reserve")
    assert await _left(sqlite_db, await _report(await _join("Three"), limits)) == Left(0, "reserve")


async def test_a_repeated_answer_of_the_broker_keeps_the_time_of_the_measurement(sqlite_db) -> None:
    from vera_shared.office.executors.broker_account_store import (
        read_broker_accounts,
        save_broker_account,
    )

    handle, now = (await register_instance(principal="broker-claude"))["instance"], datetime.now(UTC)

    async def _answer(at, measured, login="owner"):
        windows = tuple(BrokerQuotaWindow(name, 20.0, _at(days=1), measured) for name in ("5h", "week") if measured)
        await save_broker_account("broker-claude", handle, ("claude", login),
                                  BrokerAccount("owner", quota_windows=windows, fingerprint=MARK), at)
        async with sqlite_db() as s:
            stored = (await read_broker_accounts(s))["broker-claude"]
        assert stored.capacity_at == at
        return stored.received.get(measured)

    first, same, later = now - timedelta(seconds=40), _at(minutes=2), _at(minutes=3)
    assert await _answer(first, same) == first
    assert await _answer(now, same) == first
    await _answer(now, None)  # an answer without windows says nothing about the measurement
    assert await _answer(now, same) == first
    handle = (await register_instance(principal="broker-claude", resume=handle))["instance"]
    assert await _answer(now, same) == first
    handle = (await register_instance(principal="broker-claude"))["instance"]  # the bot was started again
    assert await _answer(now, same) == first
    assert await _answer(now, later) == now
    assert await _answer(now + timedelta(seconds=1), later, "claude-2") == now + timedelta(seconds=1)


async def test_the_first_answer_of_the_broker_dates_the_measurement(sqlite_db, monkeypatch) -> None:
    """A run that began and ended between two answers with one measurement stays counted."""
    normal = _windows
    monkeypatch.setitem(globals(), "_windows", lambda *a, **k: normal(*a, **{**k, "ago": -4}))
    one, two = await _servers(sqlite_db, used=80.0, answered=5)
    monkeypatch.setitem(globals(), "_windows", normal)
    await _run_is_over(sqlite_db, seconds=30)
    assert (await _left(sqlite_db, one)).cards == 1  # received a moment ago, after that run
    async with sqlite_db() as s:
        for row in await s.scalars(select(RoomLeaseInstanceRow).where(RoomLeaseInstanceRow.principal.like("broker-%"))):
            record = row.client_info[ACCOUNT_KEY]
            measured = record["account"]["quota_windows"][0]["measured_at"]
            week = record["account"]["quota_windows"][1]["measured_at"]
            row.client_info = {**row.client_info, ACCOUNT_KEY: {
                **record, "received": {measured: _at(seconds=-50), week: _at(seconds=-50)}}}
    assert [await _left(sqlite_db, who) for who in (one, two)] == [Left(0, "reserve")] * 2


async def _requeue(db, key, action="pm_requeue", **ago):
    """What `pm_recovery.recover` writes for a time that is over, a lost holder or a finished check."""
    async with db() as s:
        row = await s.get(RoomTaskRow, ("main", key))
        s.add(RoomTaskEventRow(room="main", task_id=key, kind="watchdog_action", agent="watchdog",
                               fencing_token=row.fencing_token, at=utc_naive_now() - timedelta(**ago),
                               data={"action": action, "previous_holder": row.lease_holder}))
        row.status, row.lease_holder, row.lease_until, row.holder_instance = "open", None, None, None


@pytest.mark.parametrize(("action", "cards"), [("pm_requeue", 4), ("snooze", 3)])
async def test_a_return_by_the_watchdog_before_the_measurement_ends_the_work(sqlite_db, action, cards) -> None:
    one, other = await _report(await _join("One"), _windows(50)), await _report(
        await _join("Other"), provider="openai")
    await _add(sqlite_db, _card("w1"))
    await _work("w1", one, None)
    await _measured_earlier(sqlite_db)
    await _requeue(sqlite_db, "w1", action, minutes=3)
    await _work("w1", other, None)  # after the measurement, which is a minute old
    assert (await _left(sqlite_db, one, "zz")).cards == cards


@pytest.mark.parametrize("held", [True, False])
async def test_a_return_by_the_watchdog_after_the_measurement_is_counted(sqlite_db, held) -> None:
    one = await _report(await _join("One"), _windows(50))
    await _add(sqlite_db, _card("w1"))
    await _work("w1", one, None if held else "open")
    await _measured_earlier(sqlite_db)
    await _requeue(sqlite_db, "w1")
    assert (await _left(sqlite_db, one, "zz")).cards == (3 if held else 4)


async def test_holders_that_accepted_an_offer_are_counted_apart(sqlite_db) -> None:
    """Without a batch the journal of an accepted offer names the holder as `executor_id`."""
    from vera_shared.office.quota_spending import session_cards

    who = [(await _join(name)).split("~")[0] for name in ("One", "Two", "Three")]
    await _add(sqlite_db, _card("b1", fencing_token=4), *(RoomTaskEventRow(
        room="main", task_id="b1", kind=kind, agent="dot", fencing_token=fence, at=utc_naive_now(),
        data={"via": "office_accept", "executor_id": ident} if kind == "claimed" else {})
        for fence, ident in enumerate(who, 1) for kind in ("claimed", "released")))
    async with sqlite_db() as s:
        assert len(await session_cards(s, datetime.now(UTC) - timedelta(minutes=1))) == 3
