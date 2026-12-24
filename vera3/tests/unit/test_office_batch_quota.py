"""The subscription of a session decides how many cards its batch may have. That no quota lock is taken: PostgreSQL test."""
from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, update
from test_office_batch_delivery import _ask, _ids
from test_office_batch_queue import PR, _add, coder  # noqa: F401
from test_office_self_pickup import _card, _join
from vera_shared.db import engine as engine_module
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import batch_quota
from vera_shared.office.batch_delivery import MAX_CARDS, batch_limit
from vera_shared.office.batch_quota import Left, cards_left
from vera_shared.office.executors.broker_account_store import ACCOUNT_KEY
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow
from vera_shared.office.registry import passport
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
MAIL = "One@Example.invalid"
UNKNOWN = Left(1, "unknown")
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
                         "holder_instance": handle and handle.split("~")[0],
                         "lease_until": utc_naive_now() + timedelta(hours=1)} | fields)


def _family(count=5):
    return [_card(f"a{n}", refs=PR, paths=[f"a{n}.py"]) for n in range(1, count + 1)]


@pytest.mark.parametrize(("used", "week", "left"), [
    (0, 0, 9), (50, 10, 4), (60, 10, 3), (60.1, 10, 2), (80, 10, 1), (85, 10, 1), (90, 10, 1), (100, 100, 1),
    (0, 84, 3), (0, 90, 1)])
async def test_a_tenth_of_each_window_stays(sqlite_db, used, week, left) -> None:
    one = await _report(await _join("One"), _windows(used, week))
    assert await _left(sqlite_db, one) == Left(left, "reserve")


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
async def test_what_is_not_known_for_sure_gives_one_card(sqlite_db, limits, fields) -> None:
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


async def test_a_window_of_one_model_counts_as_the_week(sqlite_db) -> None:
    extra = {"window": "week_fable", "percent_used": 86}
    one = await _report(await _join("One"), [*_windows(0, 5, week_label="Weekly · all models"), extra])
    assert (await _left(sqlite_db, one)).cards == 2


async def test_sessions_of_one_subscription_share_its_windows_and_cards(sqlite_db) -> None:
    one, two, other = [await _join(name) for name in ("One", "Two", "Other")]
    await _report(one, _windows(20))
    await _report(two, _windows(40, ago=2), mail=MAIL.lower(), provider="Claude")
    await _report(other, _windows(95), mail="other@example.invalid")
    assert [(await _left(sqlite_db, who)).cards for who in (one, two, other)] == [5, 5, 1]
    await _add(sqlite_db, _held("a1", one), _held("b1", two), _held("c1", other),
               _held("late", two, status="done", lease_until=None, updated_at=utc_naive_now()),
               _held("seen", two, status="done", lease_until=None, updated_at=utc_naive_now() - timedelta(minutes=9)))
    assert (await _left(sqlite_db, one)).cards == 3  # b1 and late. a1 is the card that is given now
    assert (await _left(sqlite_db, one, "zz")).cards == 2


async def test_one_address_with_two_plans_is_ambiguous(sqlite_db) -> None:
    one, two = await _report(await _join("One")), await _report(await _join("Two"), plan="Team")
    assert await _left(sqlite_db, one) == await _left(sqlite_db, two) == UNKNOWN


async def test_one_address_at_two_providers_is_two_subscriptions(sqlite_db) -> None:
    one = await _report(await _join("One"), _windows(20))
    two = await _report(await _join("Two"), _windows(70), provider="openai")
    await _add(sqlite_db, _held("b1", two))
    assert [(await _left(sqlite_db, who)).cards for who in (one, two)] == [7, 1]


async def test_whoever_is_unknown_may_be_spending_the_same_subscription(sqlite_db) -> None:
    one, silent = await _report(await _join("One")), await _join("Silent")
    servers = [(await register_instance(principal=f"broker-{name}"))["instance"] for name in ("claude", "codex")]
    async with sqlite_db() as s:
        s.add_all([OfficeExecutorRow(executor_id=handle.split("~")[0], principal=f"broker-{name}", machine="",
                                     runtime=f"aibroker-{name}", epoch=1)
                   for handle, name in zip(servers, ("claude", "codex"), strict=True)])
    await _add(sqlite_db, _held("b1", silent), _held("b2", None, "codex"),
               _held("b3", servers[0], "broker-claude"), _held("b4", servers[1], "broker-codex"))
    assert (await _left(sqlite_db, one)).cards == 4  # all but the run of the other provider


def _broker_account(name, used, mark=MARK):
    windows = tuple(BrokerQuotaWindow(w["window"], w["percent_used"], w["resets_at"], w["measured_at"])
                    for w in _windows(used, label="5h"))
    return asdict(BrokerAccount(name, quota_windows=windows, fingerprint=mark))


async def _servers(db, second=MARK, answered=0):
    """Two names of one Claude subscription, as in production, unless the second mark differs."""
    found = []
    for principal, name, mark in (("broker-claude", "owner", MARK), ("broker-claude2", "claude-2", second)):
        handle = (await register_instance(principal=principal))["instance"]
        async with db() as s:
            row = await s.get(RoomLeaseInstanceRow, handle.split("~")[0])
            row.client_info = {ACCOUNT_KEY: {"epoch": row.epoch, "login": ["claude", name], "answered_at": _at(seconds=-answered),
                                             "account": _broker_account(name, 40.0, mark)}}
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


@pytest.mark.parametrize("case", ["off", "", "old", "no mark"])
async def test_a_server_executor_without_a_fresh_answer_gets_one(sqlite_db, monkeypatch, case) -> None:
    one, two = await _servers(sqlite_db, None if case == "no mark" else MARK, 61 if case == "old" else 0)
    if case in ("off", ""):
        monkeypatch.setenv("OFFICE_BROKER_AUTOSCALE", case)
    looked, read = [], batch_quota.read_broker_accounts

    async def _look(*args):
        looked.append(args)
        return await read(*args)

    monkeypatch.setattr(batch_quota, "read_broker_accounts", _look)
    assert await _left(sqlite_db, two) == UNKNOWN and bool(looked) == (case not in ("off", ""))


async def test_the_report_of_a_session_works_without_the_broker(sqlite_db, monkeypatch) -> None:
    monkeypatch.setenv("OFFICE_BROKER_AUTOSCALE", "off")
    assert (await _left(sqlite_db, await _report(await _join("One")))).cards == 7


@pytest.mark.parametrize(("used", "keys", "word"), [
    (20, ["a1", "a2", "a3", "a4"], None), (65, ["a1", "a2"], "reserve"), (95, ["a1"], "reserve"),
    (None, ["a1"], "unknown")])
async def test_the_answer_says_why_the_batch_is_small(sqlite_db, caplog, used, keys, word) -> None:
    await _add(sqlite_db, *_family())
    one = await _report(await _join("One"), _windows(used))
    with caplog.at_level(logging.INFO):
        result = await _ask(one)
    assert _ids(result) == keys and result["batch"].get("limited") == word
    assert (f"limited to {len(keys)}: {word}" in caplog.text) == bool(word)
    assert not any(secret in caplog.text + str(result["batch"]) for secret in ("xample.invalid", "one@", "One@"))


@pytest.mark.parametrize("mode", ["", "shadow", "on"])
async def test_nothing_is_read_unless_a_batch_is_possible(sqlite_db, monkeypatch, mode) -> None:
    monkeypatch.setenv("OFFICE_PM_BATCHES", mode)
    monkeypatch.setattr("vera_shared.office.batch_delivery.cards_left", None)
    await _add(sqlite_db, *_family(), _card("far", priority=0, paths=["far.py"]))
    asked = await _ask(await _join("One"), 1 if mode == "on" else MAX_CARDS)
    assert asked["action"] == "claimed"
    if mode == "on":  # a card without relatives
        await _add(sqlite_db, _card("p0", priority=0, paths=["p0.py"]))
        assert _ids(await _ask(await _join("Two"))) == ["p0"]


async def test_a_failure_gives_one_card_and_says_no_more(sqlite_db, monkeypatch, caplog) -> None:
    async def _broken(*_args):
        raise RuntimeError(MAIL)

    monkeypatch.setattr(batch_quota, "_own_report", _broken)
    await _add(sqlite_db, *_family())
    result = await _ask(await _join("One"))
    assert _ids(result) == ["a1"] and result["batch"]["limited"] == "unknown"
    assert "batch without its quota: RuntimeError" in caplog.text and MAIL not in caplog.text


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
    assert set(said) <= {"SELECT", "SAVEPOINT", "RELEASE"} and said.count("SELECT") <= 4
    async with sqlite_db() as s:
        assert (await s.get(RoomTaskRow, ("main", "b1"))).lease_holder == "dot"
