"""Учётка и лимиты серверных исполнителей: поле account в capacity брокера (AIbroker#314),
паспорт (plan, broker_account, limits_source=broker_spend), группы «Агентов» и подбор."""
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_broker_fake import FakeBroker  # noqa: E402
from vera_shared.db import (  # noqa: F401, E402 — таблицы для sqlite_db
    models_office_access,
    models_office_dispatch,
    models_office_offers,
    models_office_registry,
    models_office_routing,
    models_room_lease,
)
from vera_shared.office.executors.broker_config import parse_workers  # noqa: E402
from vera_shared.office.executors.broker_http import (  # noqa: E402
    HttpBrokerJobs,
    parse_account,
)
from vera_shared.office.executors.broker_port import (  # noqa: E402
    BrokerAbsentWindow,
    BrokerAccount,
    BrokerQuotaWindow,
)

pytestmark = pytest.mark.asyncio
KEY = "aib_test_executor_key"
MODEL = "claude-sonnet-5-5"
CAPACITY = {"enabled": True, "slots": 2, "in_flight": 1, "waiting_quota": 0, "free": 1,
            "projects": ["office"]}


def _at(hours: float) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def _window(window: str, used: float, *, resets: float = 2, measured: float = 0) -> dict:
    return {"window": window, "percent_used": used, "resets_at": _at(resets),
            "measured_at": _at(measured)}


def _account(account_id: str = "owner", used: float = 40, *, plan: str = "Max",
             resets: float = 2) -> BrokerAccount:
    return BrokerAccount(account_id, plan, (
        BrokerQuotaWindow("5h", float(used), _at(resets), _at(0)),
        BrokerQuotaWindow("week", 12.0, _at(100), _at(0))))


async def _capacity(body: dict):
    c = HttpBrokerJobs("http://broker.test", KEY,
                       transport=httpx.MockTransport(lambda req: httpx.Response(200, json=body)))
    return await c.capacity("agent:claude")


# --- broker_http: разбор поля account ---------------------------------------------------

async def test_full_account_is_parsed_with_utc_windows() -> None:
    cap = await _capacity({**CAPACITY, "account": {
        "account_id": "claude-2", "plan": "Max 20x", "quota_windows": [
            {"window": "week", "percent_used": 12, "resets_at": "2026-12-28T00:00:00Z",
             "measured_at": "2026-12-22T10:00:00+03:00"},
            {"window": "5h", "percent_used": 64.5, "resets_at": "2026-12-22T15:00:00+00:00",
             "measured_at": "2026-12-22T07:00:00Z"}]}})
    assert (cap.free, cap.projects) == (1, frozenset({"office"}))
    assert cap.account == BrokerAccount("claude-2", "Max 20x", (
        BrokerQuotaWindow("5h", 64.5, "2026-12-22T15:00:00+00:00", "2026-12-22T07:00:00+00:00"),
        BrokerQuotaWindow("week", 12.0, "2026-12-28T00:00:00+00:00",
                          "2026-12-22T07:00:00+00:00")))


async def test_null_account_and_old_broker_keep_the_rest_of_capacity() -> None:
    for body in ({**CAPACITY, "account": None}, CAPACITY):
        cap = await _capacity(body)
        assert cap.account is None
        assert (cap.enabled, cap.slots, cap.in_flight, cap.free, cap.projects) == (
            True, 2, 1, 1, frozenset({"office"}))


@pytest.mark.parametrize("raw", [
    "owner", [], 7, {}, {"account_id": None}, {"account_id": ""}, {"account_id": 5},
    {"account_id": "owner@example.com"}, {"account_id": "x" * 65}, {"account_id": "-owner"},
    {"account_id": "own er"},
])
async def test_account_of_the_wrong_shape_is_none(raw) -> None:
    assert parse_account(raw) is None
    cap = await _capacity({**CAPACITY, "account": raw})
    assert cap.account is None and cap.free == 1


async def test_garbage_inside_the_account_drops_only_the_bad_parts() -> None:
    good = _window("5h", 30)
    account = parse_account({"account_id": "owner", "plan": 5, "quota_windows": [
        good, {**good, "window": "1d"}, {**good, "window": "week", "percent_used": "50"},
        {**good, "window": "week", "percent_used": True},
        {**good, "window": "week", "percent_used": -1},
        {**good, "window": "week", "resets_at": "2026-12-23T00:00:00"},  # без пояса
        {**good, "window": "week", "measured_at": "вчера"},
        {**good, "window": "week", "resets_at": None}, "5h", None]})
    assert account is not None and (account.account_id, account.plan) == ("owner", None)
    assert [w.window for w in account.quota_windows] == ["5h"]
    for windows in ("x", None, {"5h": 1}):
        parsed = parse_account({"account_id": "owner", "plan": "Pro", "quota_windows": windows})
        assert parsed == BrokerAccount("owner", "Pro", ())
    for plan in ("", "   ", "x" * 65, "a\nb"):
        assert parse_account({"account_id": "owner", "plan": plan}).plan is None


async def test_repeated_window_keeps_the_latest_measurement() -> None:
    account = parse_account({"account_id": "owner", "quota_windows": [
        _window("5h", 90, measured=-1), _window("5h", 20, measured=0)]})
    assert [w.percent_used for w in account.quota_windows] == [20.0]


async def test_only_an_explicit_answer_marks_a_window_as_absent() -> None:
    at = _at(0)
    gone = {"window": "5h", "not_applicable": True, "measured_at": at}
    account = parse_account({"account_id": "owner", "quota_windows": [gone, _window("week", 30)]})
    assert account.absent_windows == (BrokerAbsentWindow("5h", at),)
    assert [w.window for w in account.quota_windows] == ["week"]
    for raw in ({**gone, "not_applicable": "true"}, {**gone, "not_applicable": 1},
                {**gone, "not_applicable": False}, {**gone, "measured_at": None},
                {**gone, "window": "1d"}, {"window": "5h", "measured_at": at}, None):
        assert parse_account({"account_id": "owner", "quota_windows": [raw]}).absent_windows == ()


@pytest.mark.parametrize(("raw", "kept"), [
    ("0123456789abcdef", "0123456789abcdef"), (None, None), ("", None), (7, None),
    ("0123456789ABCDEF", None), ("abc", None), ("owner@example.com", None), ("a" * 65, None)])
async def test_only_a_short_hex_fingerprint_is_kept(raw, kept) -> None:
    assert parse_account({"account_id": "owner", "account_fingerprint": raw}).fingerprint == kept
    assert parse_account({"account_id": "owner"}).fingerprint is None


async def test_reason_of_unknown_limits_is_kept_only_without_windows() -> None:
    raw = {"account_id": "owner", "quota_windows": [],
           "quota_unknown": "not_measured"}
    assert parse_account(raw).quota_unknown == "not_measured"
    known = parse_account({**raw, "quota_windows": [_window("5h", 30)]})
    assert known.quota_unknown is None
    for reason in (None, "", 5, ["not_measured"], "что-то новое"):
        assert parse_account({**raw, "quota_unknown": reason}).quota_unknown is None


# --- адаптер: hello и office_report ----------------------------------------------------

@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "broker-claude:primary,broker-claude2:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")  # здесь проверяется раздача оферами


def _executor(broker: FakeBroker, entry: str = f"broker-claude=claude:{MODEL}@owner"):
    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.registry.directory import NoVerifiedAccess

    (worker,) = parse_workers(entry)
    return BrokerExecutor(worker, broker, access=NoVerifiedAccess())


async def _reg(db, ex):
    from vera_shared.db.models_office_registry import OfficeExecutorRow

    async with db() as s:
        return await s.get(OfficeExecutorRow, ex.holder.instance_id)


async def _reports(db, ex) -> int:
    from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report

    async with db() as s:
        return len((await s.execute(select(Report.id).where(
            Report.executor_id == ex.holder.instance_id))).all())


async def test_hello_and_report_carry_plan_account_and_windows(sqlite_db, env) -> None:
    broker = FakeBroker()
    broker.account = _account("owner", 40)
    ex = _executor(broker)
    await ex.register()
    row = await _reg(sqlite_db, ex)
    assert (row.plan, row.broker_account, row.account_label, row.account_provider) == (
        "Max", "owner", None, None)
    assert await ex.sync_account() is True
    row = await _reg(sqlite_db, ex)
    assert row.limits_source == "broker_spend" and row.limits_measured_at is not None
    assert [(w["window"], w["percent_used"]) for w in row.limits] == [("5h", 40.0), ("week", 12.0)]
    assert row.account_label is None  # email не выдумывается
    assert await _reports(sqlite_db, ex) == 1


async def test_report_is_throttled_unless_the_percent_changes(sqlite_db, env) -> None:
    from vera_shared.office.executors import broker_account_report

    broker = FakeBroker()
    broker.account = _account("owner", 40)
    ex = _executor(broker)
    await ex.register()
    assert await ex.sync_account() is True
    assert await ex.sync_account() is False  # те же значения раньше 30 минут
    broker.account = _account("owner", 55)
    ex._account_at = float("-inf")  # обычный опрос: ёмкость читается заново
    assert await ex.sync_account() is True
    assert (await _reg(sqlite_db, ex)).limits[0]["percent_used"] == 55.0
    ex._account_at = float("-inf")
    assert await ex.sync_account() is False
    ex._reported_at -= broker_account_report.ACCOUNT_REPORT_EVERY_S
    assert await ex.sync_account() is True  # прошло 30 минут: тот же замер пишется снова
    assert await _reports(sqlite_db, ex) == 3


async def test_lost_windows_are_cleared_once_and_not_shown_as_fresh(sqlite_db, env) -> None:
    broker = FakeBroker()
    broker.account = _account("owner", 40)
    ex = _executor(broker)
    await ex.register()
    await ex.sync_account()
    broker.account = BrokerAccount("owner", "Max", ())
    ex._account_at = float("-inf")
    assert await ex.sync_account() is True
    row = await _reg(sqlite_db, ex)
    assert (row.limits, row.limits_measured_at, row.limits_source) == (None, None, "unknown")
    assert row.broker_account == "owner"
    ex._account_at = float("-inf")
    assert await ex.sync_account() is False


@pytest.mark.parametrize("reason, source", [
    ("login_unconfirmed", "broker_login"), ("not_measured", "broker_unread"),
    ("provider_no_data", "broker_no_data"), (None, "unknown")])
async def test_report_says_why_the_limits_are_unknown(
        sqlite_db, env, reason, source) -> None:
    broker = FakeBroker()
    broker.account = BrokerAccount("owner", "Max", (), reason)
    ex = _executor(broker)
    await ex.register()
    assert await ex.sync_account() is True
    row = await _reg(sqlite_db, ex)
    assert (row.limits, row.limits_measured_at) == (None, None)
    assert row.limits_source == source
    assert len(source) <= 16  # office_executors.limits_source
    ex._account_at = float("-inf")
    assert await ex.sync_account() is False  # та же причина второй раз не пишется
    broker.account = _account("owner", 40)
    ex._account_at = float("-inf")
    assert await ex.sync_account() is True
    assert (await _reg(sqlite_db, ex)).limits_source == "broker_spend"


async def test_old_broker_reports_nothing(sqlite_db, env) -> None:
    broker = FakeBroker()  # без поля account
    ex = _executor(broker)
    await ex.register()
    ex._account_at = float("-inf")
    assert await ex.sync_account() is False
    row = await _reg(sqlite_db, ex)
    assert (row.plan, row.broker_account, row.limits) == (None, None, None)
    assert await _reports(sqlite_db, ex) == 0


async def test_silent_broker_keeps_the_last_report(sqlite_db, env) -> None:
    broker = FakeBroker()
    broker.account = _account("owner", 40)
    ex = _executor(broker)
    await ex.register()
    await ex.sync_account()
    broker.down = True
    ex._account_at = float("-inf")
    assert await ex.sync_account() is False
    assert (await _reg(sqlite_db, ex)).limits[0]["percent_used"] == 40.0


async def test_exhausted_window_is_seen_by_the_pick(sqlite_db, env) -> None:
    from vera_shared.office.pick.rank import PickCandidate, limits_exhausted, pick

    broker = FakeBroker()
    broker.account = _account("owner", 100, resets=1)
    ex = _executor(broker)
    await ex.register()
    await ex.sync_account()
    row = await _reg(sqlite_db, ex)
    now = datetime.now(UTC)
    assert limits_exhausted(row.quota_state, row.limits, now)
    candidate = PickCandidate(row.executor_id, "primary", "ready", now + timedelta(hours=3),
                              row.quota_state, row.runtime, 0, 1, frozenset({"office"}),
                              limits=tuple(row.limits))
    assert pick("office", [candidate], None, now=now).reason == "none_free"
    assert pick("office", [candidate], None, now=now + timedelta(hours=2)).reason == "picked"
    broker.account = _account("owner", 100, resets=-1)  # сброс уже прошёл
    ex._account_at = float("-inf")
    await ex.sync_account()
    assert not limits_exhausted("ok", (await _reg(sqlite_db, ex)).limits, now)


# --- «Агенты»: учётка брокера в группе -------------------------------------------------

def _registered(row, reference: str):
    from dashboard.console.overview_contracts import RegisteredExecutor
    from dashboard.console.passport_view import passport_view

    return RegisteredExecutor(
        reference=reference, label=reference, principal=row.principal, account=None,
        runtime=row.runtime, machine=row.machine, status="ready", status_source="probe",
        last_seen_at=row.last_seen_at, ready_until=None, claimed_projects=[],
        verified_projects=[], quota_report=None, passport=passport_view(row))


async def test_two_broker_accounts_are_two_groups_without_email(sqlite_db, env) -> None:
    from dashboard.console.agents_screen import build_groups, missing_passport

    first, second = FakeBroker(), FakeBroker()
    first.account, second.account = _account("owner", 40), _account("claude-2", 70, plan="Pro")
    a = _executor(first, f"broker-claude=claude:{MODEL}@owner")
    b = _executor(second, f"broker-claude2=claude:{MODEL}@claude-2")
    for ex in (a, b):
        await ex.register()
        await ex.sync_account()
    row_a = await _reg(sqlite_db, a)
    rows = [_registered(row_a, "ref-a"), _registered(await _reg(sqlite_db, b), "ref-b")]
    assert [r.passport.broker_account for r in rows] == ["owner", "claude-2"]
    assert all(r.passport.account_label is None and r.passport.account_key is None for r in rows)
    assert all("account" not in missing_passport(r) and "limits" not in missing_passport(r)
               for r in rows)
    groups = build_groups(rows, {}, {}, datetime.now(UTC).replace(tzinfo=None))
    assert sorted((g.broker_account, g.plan, g.limits_source, [s.reference for s in g.sessions])
                  for g in groups) == [("claude-2", "Pro", "broker_spend", ["ref-b"]),
                                       ("owner", "Max", "broker_spend", ["ref-a"])]
    assert all(g.label is None and g.provider is None for g in groups)
    assert {g.key for g in groups} == {"broker:aibroker-claude:owner",
                                       "broker:aibroker-claude:claude-2"}
    same = build_groups([rows[0], _registered(row_a, "ref-c")], {}, {},
                        datetime.now(UTC).replace(tzinfo=None))
    assert len(same) == 1 and len(same[0].sessions) == 2


async def test_group_source_is_that_of_the_shown_windows(sqlite_db, env) -> None:
    from dashboard.console.agents_screen import build_groups

    broker = FakeBroker()
    broker.account = _account("owner", 40)
    ex = _executor(broker)
    await ex.register()
    await ex.sync_account()
    live = _registered(await _reg(sqlite_db, ex), "ref-live")
    unread, unknown = (
        live.passport.model_copy(update={"limits": None, "limits_source": x})
        for x in ("broker_unread", "unknown"))
    old = live.model_copy(update={"reference": "ref-old", "status": "offline",
                                  "passport": unknown})
    now = datetime.now(UTC).replace(tzinfo=None)
    (group,) = build_groups([live, old], {}, {}, now)
    assert (group.limits_source, len(group.windows)) == ("broker_spend", 2)
    waiting = live.model_copy(update={"passport": unread})
    (group,) = build_groups([waiting, old], {}, {}, now)
    assert (group.limits_source, group.windows) == ("broker_unread", [])


async def test_broker_account_name_is_not_an_email() -> None:
    from dashboard.console.passport_view import broker_account_name

    assert [broker_account_name(v) for v in ("owner", "claude-2", "a@b.com", "", None, 5,
                                             "x" * 65)] == ["owner", "claude-2"] + [None] * 5
