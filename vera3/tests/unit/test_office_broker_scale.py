"""Число серверных исполнителей по ресурсам и лимитам (broker_scale, поручение 23.12):
общий потолок и общая учётка, гонка двух исполнителей, нехватка памяти, давление и swap,
один замер — не норма, устаревшие, сброшенные и противоречивые лимиты, отказ брокера,
уменьшение без срыва идущих прогонов, режимы off/shadow/on и связка с исполнителем."""
from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vera_shared.office.executors import broker_scale as sc  # noqa: E402
from vera_shared.office.executors.broker_port import (  # noqa: E402
    BrokerAccount,
    BrokerCapacity,
    BrokerQuotaWindow,
)

NOW = datetime(2026, 12, 23, 13, 0, tzinfo=UTC)
ON = sc.ScaleSettings(mode="on", max_total=10)


def _iso(delta: timedelta) -> str:
    return (NOW + delta).isoformat()


def _account(used5: float = 20, usedw: float = 10, *, account_id: str = "owner",
             measured: timedelta = -timedelta(minutes=5),
             resets: timedelta = timedelta(hours=2)) -> BrokerAccount:
    return BrokerAccount(account_id, "Max", (
        BrokerQuotaWindow("5h", float(used5), _iso(resets), _iso(measured)),
        BrokerQuotaWindow("week", float(usedw), _iso(timedelta(days=3)), _iso(measured))))


def _cap(free: int = 8, slots: int = 8, enabled: bool = True,
         account: BrokerAccount | None = None) -> BrokerCapacity:
    return BrokerCapacity("agent:claude", enabled, slots, slots - free, 0, free,
                          frozenset({"office"}), account)


@dataclass(eq=False)
class Member:
    principal: str = "broker-claude"
    account_id: str = "owner"
    static_parallel: int = 1
    active: int = 0
    last_capacity: BrokerCapacity | None = None
    last_account: BrokerAccount | None = None


def _member(**kw) -> Member:
    account = kw.pop("account", _account())
    m = Member(**kw)
    m.last_account = account
    if m.last_capacity is None:
        m.last_capacity = _cap(account=account)
    return m


def _sample(at: timedelta, *, avail: float = 6000, swap: float = 500, psi: float | None = 0.5,
            cpus: int = 4, total: float = 7747, swap_total: float = 4095) -> sc.HostSample:
    return sc.HostSample(NOW + at, cpus, total, avail, swap_total, swap, psi)


def _history(*samples: sc.HostSample) -> sc.HostHistory:
    h = sc.HostHistory()
    for s in samples:
        h.add(s)
    return h


def _calm(**kw) -> sc.HostView:
    return _history(*(_sample(-timedelta(minutes=m), **kw) for m in (6, 3, 0))).view(NOW)


def _plan(me, everyone=(), host=None, settings=ON):
    return sc.plan_for(me, list(everyone) or [me], host if host is not None else _calm(),
                       settings, NOW)


# --- настройки ------------------------------------------------------------------------------

def test_settings_default_to_off_and_reject_nonsense(monkeypatch) -> None:
    for env in (sc.MODE_ENV, sc.MAX_ENV, sc.RUN_QUOTA_ENV, sc.RUN_PEAK_ENV, sc.RESERVE_ENV):
        monkeypatch.delenv(env, raising=False)
    s = sc.configured_settings()
    assert (s.mode, s.max_total, s.run_quota) == ("off", 4, {"5h": 10.0, "week": 2.0})
    assert [sc.parse_mode(v) for v in (None, "", " Shadow ", "ON")] == ["off", "off", "shadow", "on"]
    assert sc.parse_max("10") == 10 and sc.parse_run_quota("5h:5") == {"5h": 5.0, "week": 2.0}
    for bad in (lambda: sc.parse_mode("auto"), lambda: sc.parse_max("11"),
                lambda: sc.parse_max("2.5"), lambda: sc.parse_max("0"),
                lambda: sc.parse_run_quota("day:5"), lambda: sc.parse_run_quota("5h:0"),
                lambda: sc.parse_run_quota("5h:"), lambda: sc.parse_run_quota("5h:101")):
        with pytest.raises(ValueError):
            bad()


def test_host_sample_is_read_from_proc_text() -> None:
    meminfo = ("MemTotal:        7932928 kB\nMemFree: 100 kB\nMemAvailable:    2266112 kB\n"
               "SwapTotal:       4193280 kB\nSwapFree:        2339840 kB\n")
    psi = "some avg10=1.50 avg60=3.25 avg300=0.10 total=1\nfull avg10=0 avg60=0 avg300=0 total=0\n"
    s = sc.parse_host(meminfo, psi, 4, NOW)
    assert s is not None
    assert (s.cpus, round(s.mem_total_mb), round(s.mem_available_mb), round(s.swap_used_mb),
            s.psi_memory) == (4, 7747, 2213, 1810, 3.25)
    assert sc.parse_host(meminfo, None, 4, NOW).psi_memory is None  # ядро без PSI
    assert sc.parse_host("MemTotal: 1 kB\n", psi, 4, NOW) is None
    assert sc.parse_host(meminfo, psi, None, NOW) is None


# --- ресурсы сервера ----------------------------------------------------------------------

def test_one_sample_is_not_a_norm_and_keeps_the_static_n() -> None:
    one = _history(_sample(timedelta(0))).view(NOW)
    plan = _plan(_member(static_parallel=2), host=one)
    assert (plan.automatic, plan.limit) == (False, 2)
    assert any("мало для решения" in r for r in plan.reasons)
    short = _history(*(_sample(-timedelta(seconds=s)) for s in (60, 30, 0))).view(NOW)
    assert _plan(_member(), host=short).automatic is False  # три замера за минуту — тоже мало


def test_the_worst_sample_of_the_window_decides() -> None:
    host = _history(_sample(-timedelta(minutes=10), avail=1500),
                    _sample(-timedelta(minutes=5), avail=7000),
                    _sample(timedelta(0), avail=7000)).view(NOW)
    assert host.mem_available_mb == 1500
    # (1500 - 1024) // 1024 = 0 сверх идущих, но первый прогон без давления разрешён
    assert _plan(_member(), host=host).limit == 1
    assert _plan(_member(active=1), host=host).new == 0
    old = _history(_sample(-timedelta(minutes=20), avail=100)).view(NOW)
    assert old is None  # старше окна замер забывается


def test_memory_and_cores_limit_the_host_total() -> None:
    plan = _plan(_member(), host=_calm(avail=6000))
    # память: (6000-1024)//1024 = 4; ядра: 4-1 = 3
    assert (plan.automatic, plan.limit) == (True, 3)
    assert _plan(_member(), host=_calm(avail=2213)).limit == 1  # замер 12:52: один прогон
    small = _member(account=_account(used5=0))
    small.last_capacity = _cap(free=12, slots=12, account=small.last_account)
    ten = _plan(small, host=_calm(avail=30000, cpus=12),
                settings=replace(ON, run_peak_mb=512, run_quota={"5h": 5.0, "week": 2.0}))
    assert ten.limit == 10  # мелкие задачи на большом сервере — до потолка


@pytest.mark.parametrize("kw", [{"psi": 12.0}, {"swap": 2600}])
def test_pressure_or_full_swap_stops_new_runs_but_not_running_ones(kw) -> None:
    plan = _plan(_member(active=2), host=_calm(**kw))
    assert (plan.new, plan.limit, plan.automatic) == (0, 2, True)
    assert _plan(_member(), host=_calm(**kw)).limit == 0


def test_growing_swap_stops_new_runs() -> None:
    host = _history(_sample(-timedelta(minutes=6), swap=500), _sample(-timedelta(minutes=3), swap=700),
                    _sample(timedelta(0), swap=900)).view(NOW)
    assert host.swap_growth_mb == 400 and _plan(_member(), host=host).limit == 0


# --- лимиты подписки ----------------------------------------------------------------------

def test_quota_fits_runs_above_the_ten_percent_floor() -> None:
    # 5h: осталось 45%, выше 10% — 35%, по 10% на прогон — 3; week: (90-10)/2 = 40
    plan = _plan(_member(account=_account(used5=55)), host=_calm(avail=30000, cpus=16))
    assert plan.limit == 3 and any("прогонов учётки до 3" in r for r in plan.reasons)


@pytest.mark.parametrize(("used5", "usedw"), [(91, 10), (10, 95), (100, 10), (120, 10)])
def test_a_window_below_ten_percent_stops_new_runs(used5, usedw) -> None:
    plan = _plan(_member(account=_account(used5, usedw)))
    assert (plan.new, plan.automatic) == (0, True)
    # ровно 10% и меньше одной оценки сверху — тоже нет места
    assert _plan(_member(account=_account(85, 10))).new == 0


def test_shared_account_counts_runs_of_every_executor() -> None:
    a = _member(principal="broker-claude", active=1, account=_account(used5=60))
    b = _member(principal="broker-claude2", account=_account(used5=60))
    other = _member(principal="broker-codex", account_id="codex-1",
                    account=_account(used5=60, account_id="codex-1"))
    # 5h: (40-10)/10 = 3 прогона на учётку, один уже идёт у соседа
    assert _plan(b, [a, b, other], host=_calm(avail=30000, cpus=16)).new == 2
    assert _plan(other, [a, b, other], host=_calm(avail=30000, cpus=16)).new == 3


def test_two_executors_race_for_the_last_quota_slot() -> None:
    account = _account(used5=70)  # (30-10)/10 = 2 прогона
    a = _member(principal="broker-claude", active=1, account=account)
    b = _member(principal="broker-claude2", account=account)
    board = sc.ScaleBoard(ON, sampler=lambda: None, clock=lambda: NOW)
    board.history = _history(*(_sample(-timedelta(minutes=m), avail=30000, cpus=16)
                               for m in (6, 3, 0)))
    board.join(a)
    board.join(b)
    assert board.limit(b) == 1 and board.limit(a) == 2
    b.active = 1  # b взял последний слот учётки на своём такте
    assert board.limit(a) == 1 and board.limit(b) == 1  # у a нового нет


@pytest.mark.parametrize("account", [
    None,
    BrokerAccount("owner", "Max", (), "not_measured"),
    BrokerAccount("owner", "Max", (_account().quota_windows[0],)),  # нет недельного окна
])
def test_unknown_quota_does_not_scale(account) -> None:
    m = _member(static_parallel=2)
    m.last_account = account
    plan = _plan(m, host=_calm(avail=30000, cpus=16))
    assert (plan.automatic, plan.limit) == (False, 2)


@pytest.mark.parametrize("account", [
    _account(measured=-timedelta(hours=1)),        # брокер давно не мерил
    _account(resets=-timedelta(minutes=1)),         # окно уже сброшено, процент прежний
])
def test_stale_quota_does_not_scale(account) -> None:
    plan = _plan(_member(static_parallel=1, account=account), host=_calm(avail=30000, cpus=16))
    assert (plan.automatic, plan.limit) == (False, 1)
    assert sc.quota_view("owner", [account], NOW).state == "stale"


def test_after_the_reset_a_fresh_measurement_scales_again() -> None:
    m = _member(account=_account(used5=95))
    assert _plan(m).new == 0
    m.last_account = _account(used5=3, measured=-timedelta(minutes=1), resets=timedelta(hours=5))
    assert _plan(m).new == 3  # ограничивают ядра


def test_conflicting_quota_does_not_scale() -> None:
    wrong = _member(static_parallel=1, account=_account(account_id="claude-2"))
    assert sc.quota_view("owner", [wrong.last_account], NOW).state == "conflict"
    assert _plan(wrong).automatic is False
    future = _account(measured=timedelta(hours=1))
    assert sc.quota_view("owner", [future], NOW).state == "conflict"
    a = _member(principal="broker-claude", account=_account(used5=20))
    b = _member(principal="broker-claude2", account=_account(used5=60))  # тот же замер, другой %
    assert sc.quota_view("owner", [a.last_account, b.last_account], NOW).state == "conflict"
    assert _plan(a, [a, b]).automatic is False


def test_duplicate_windows_of_one_executor_are_not_a_conflict() -> None:
    same = _account(used5=40)
    view = sc.quota_view("owner", [same, same], NOW)
    assert view.state == "ok" and view.used["5h"] == 40.0


# --- брокер и потолок -------------------------------------------------------------------

def test_broker_refusal_or_no_free_slot_stops_new_runs() -> None:
    off = _member()
    off.last_capacity = _cap(enabled=False, account=off.last_account)
    assert _plan(off).new == 0
    full = _member()
    full.last_capacity = _cap(free=0, slots=1, account=full.last_account)  # max_parallel=1 брокера
    plan = _plan(full)
    assert plan.new == 0 and any("слотов 1, свободно 0" in r for r in plan.reasons)
    unknown = _member(static_parallel=1)
    unknown.last_capacity = None
    assert (_plan(unknown).automatic, _plan(unknown).limit) == (False, 1)


def test_total_ceiling_covers_all_executors_of_the_server() -> None:
    a = _member(principal="broker-claude", active=2)
    b = _member(principal="broker-codex", account_id="codex-1", active=1,
                account=_account(account_id="codex-1"))
    big = _calm(avail=60000, cpus=32)
    assert _plan(b, [a, b], host=big, settings=replace(ON, max_total=3)).new == 0
    assert _plan(b, [a, b], host=big, settings=replace(ON, max_total=5)).new == 2


def test_shrinking_never_cuts_running_work() -> None:
    m = _member(active=3, account=_account(used5=88))
    plan = _plan(m)
    assert (plan.limit, plan.new) == (3, 0)  # идущие доводятся, новых нет
    m.active = 1  # два закончились
    assert _plan(m).limit == 1


# --- режимы ---------------------------------------------------------------------------

def test_modes_off_shadow_on(caplog) -> None:
    m = _member(static_parallel=1)
    samples = iter([_sample(-timedelta(minutes=m_), avail=30000, cpus=16) for m_ in (6, 3, 0)])
    board = sc.ScaleBoard(replace(ON, mode="off"), sampler=lambda: next(samples),
                          clock=lambda: NOW)
    board.join(m)
    board.sample(force=True)
    assert board.limit(m) == 1 and board.history.view(NOW) is None  # off: даже не мерит
    shadow = sc.ScaleBoard(replace(ON, mode="shadow"), sampler=lambda: next(samples),
                           clock=lambda: NOW)
    shadow.join(m)
    for _ in range(3):
        shadow.sample(force=True)
    with caplog.at_level(logging.INFO, logger=sc.__name__):
        assert shadow.limit(m) == 1  # работает прежнее /n
        shadow.limit(m)
    lines = [r.message for r in caplog.records if "broker scale shadow" in r.message]
    assert len(lines) == 1 and "N=7" in lines[0]  # пишет только смену
    on = sc.ScaleBoard(ON, sampler=lambda: None, clock=lambda: NOW)
    on.history = shadow.history
    on.join(m)
    assert on.limit(m) == 7  # 5h: (80-10)/10 = 7


def test_a_failing_sampler_does_not_break_the_tick() -> None:
    def boom():
        raise OSError("no proc")

    board = sc.ScaleBoard(ON, sampler=boom, clock=lambda: NOW)
    board.sample(force=True)
    m = _member(static_parallel=1)
    board.join(m)
    assert board.limit(m) == 1  # замеров нет — прежнее /n


# --- связка с исполнителем (SQLite) --------------------------------------------------------

@pytest.fixture
def env(monkeypatch):
    from vera_shared.office.dispatch import shadow

    monkeypatch.setattr(shadow, "ROUTER_TIMEOUT_S", 5.0)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "broker-claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "")
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", "broker-claude=claude:claude-sonnet-5-5@owner")


async def _offered_executor(db, board):
    from office_broker_fake import FakeBroker
    from office_e4_synthetic import SyntheticAccess, open_task, router, set_policy
    from vera_shared.db import (  # noqa: F401 — таблицы для sqlite_db
        models_office_access,
        models_office_dispatch,
        models_office_offers,
        models_office_registry,
        models_office_routing,
        models_room_lease,
    )
    from vera_shared.office.dispatch import live
    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.executors.broker_config import parse_workers

    broker = FakeBroker()
    now = datetime.now(UTC)  # расчёт в связке идёт по настоящим часам
    broker.account = BrokerAccount("owner", "Max", (
        BrokerQuotaWindow("5h", 20.0, (now + timedelta(hours=2)).isoformat(), now.isoformat()),
        BrokerQuotaWindow("week", 10.0, (now + timedelta(days=3)).isoformat(), now.isoformat())))
    (worker,) = parse_workers("broker-claude=claude:claude-sonnet-5-5@owner")
    ex = BrokerExecutor(worker, broker, access=SyntheticAccess(), board=board)
    board.join(ex)
    await ex.register()
    await ex.tick()
    await set_policy(db, ["broker-claude"])
    await open_task(db, "t1")
    await live.offer_due(router(), "main", "t1")
    await ex.tick()
    return ex, broker


@pytest.mark.asyncio
async def test_executor_declines_when_memory_is_short(sqlite_db, env) -> None:
    from sqlalchemy import select
    from vera_shared.db.models_office_offers import OfficeOfferRow

    board = sc.ScaleBoard(sc.ScaleSettings(mode="on"), sampler=lambda: None,
                          clock=lambda: datetime.now(UTC))
    now = datetime.now(UTC)
    for m in (6, 3, 0):
        board.history.add(replace(_sample(timedelta(0), psi=25.0), at=now - timedelta(minutes=m)))
    ex, broker = await _offered_executor(sqlite_db, board)
    async with sqlite_db() as s:
        offers = (await s.execute(select(OfficeOfferRow))).scalars().all()
    # давление памяти: заявка пустая или офер отклонён, прогона нет
    assert broker.submitted == [] and ex.runs == {}
    assert all(o.state == "declined" for o in offers)
    assert ex._announced == 1  # в базе max_parallel не бывает 0


@pytest.mark.asyncio
async def test_executor_takes_the_offer_when_the_plan_allows(sqlite_db, env) -> None:
    board = sc.ScaleBoard(sc.ScaleSettings(mode="on"), sampler=lambda: None,
                          clock=lambda: datetime.now(UTC))
    now = datetime.now(UTC)
    for m in (6, 3, 0):
        board.history.add(replace(_sample(timedelta(0), avail=30000, cpus=16),
                                  at=now - timedelta(minutes=m)))
    ex, broker = await _offered_executor(sqlite_db, board)
    assert len(broker.submitted) == 1 and len(ex.runs) == 1
    # FakeBroker всегда показывает один свободный слот: идёт 1, можно ещё 1
    assert board.plan(ex).automatic is True and ex.parallel() == 2
