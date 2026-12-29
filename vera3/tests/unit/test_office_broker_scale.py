"""Расчёт числа серверных исполнителей (broker_scale, поручение 23.12): ресурсы сервера, лимиты
учётки, резервы и режимы. Допуск исполнителей на базе — test_office_broker_admission.py."""
from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vera_shared.office.executors import broker_scale as sc  # noqa: E402
from vera_shared.office.executors import broker_scale_host as hs  # noqa: E402
from vera_shared.office.executors import broker_scale_plan as pl  # noqa: E402
from vera_shared.office.executors import broker_scale_settings as st  # noqa: E402
from vera_shared.office.executors.broker_port import (  # noqa: E402
    BrokerAbsentWindow,
    BrokerAccount,
    BrokerCapacity,
    BrokerQuotaWindow,
)
from vera_shared.office.executors.broker_quota import (  # noqa: E402
    CAPACITY_FRESH,
    QUOTA_STALE,
    QuotaView,
    quota_view,
)
from vera_shared.office.executors.broker_reservations import (  # noqa: E402
    NO_ROOM_LEFT,
    UNGATED,
    Admission,
    Load,
)

NOW = datetime(2026, 12, 23, 13, 0, tzinfo=UTC)
CLAUDE, CODEX = ("claude", "owner"), ("codex", "owner")
ALIAS = ("claude", "claude-2")
#: отпечатки двух подписок
MARK, OTHER = "a1" * 8, "b2" * 8
EMPTY = Load()
ON = st.ScaleSettings(mode="on", max_total=10)


def _iso(delta: timedelta) -> str:
    return (NOW + delta).isoformat()


def _account(used5: float = 20, usedw: float = 10, *, account_id: str = "owner",
             measured: timedelta = -timedelta(minutes=5),
             resets: timedelta = timedelta(hours=2),
             mark: str | None = MARK) -> BrokerAccount:
    return BrokerAccount(account_id, "Max", (
        BrokerQuotaWindow("5h", float(used5), _iso(resets), _iso(measured)),
        BrokerQuotaWindow("week", float(usedw), _iso(timedelta(days=3)), _iso(measured))),
        fingerprint=mark)


def _cap(free: int = 8, slots: int = 8, enabled: bool = True,
         account: BrokerAccount | None = None) -> BrokerCapacity:
    return BrokerCapacity("agent:claude", enabled, slots, slots - free, 0, free,
                          frozenset({"office"}), account)


@dataclass(eq=False)
class Member:
    principal: str = "broker-claude"
    login: tuple[str, str] = CLAUDE
    static_parallel: int = 1
    active: int = 0
    last_capacity: BrokerCapacity | None = None
    last_account: BrokerAccount | None = None
    capacity_at: datetime | None = NOW


def _member(**kw) -> Member:
    account = kw.pop("account", _account())
    m = Member(**kw)
    m.last_account = account
    if m.last_capacity is None:
        m.last_capacity = _cap(account=account)
    return m


def _view(*accounts: BrokerAccount | None) -> QuotaView:
    me, *others = (_member(principal=f"broker-{n}", account=a) for n, a in enumerate(accounts))
    return quota_view(me, others, NOW)


def _sample(at: timedelta, *, avail: float = 6000, swap: float = 500, psi: float | None = 0.5,
            cpus: int = 4, total: float = 7747, swap_total: float = 4095) -> hs.HostSample:
    return hs.HostSample(NOW + at, cpus, total, avail, swap_total, swap, psi)


def _history(*samples: hs.HostSample) -> hs.HostHistory:
    h = hs.HostHistory()
    for s in samples:
        h.add(s)
    return h


def _calm(**kw) -> hs.HostView:
    return _history(*(_sample(-timedelta(minutes=m), **kw) for m in (6, 3, 0))).view(NOW)


BIG = {"avail": 60000, "cpus": 32}


def _plan(me, everyone=(), host=None, settings=ON, load=EMPTY, own=None):
    return pl.plan_for(me, list(everyone) or [me], host if host is not None else _calm(), load,
                       settings, NOW, own=own)


# --- настройки ------------------------------------------------------------------------------

def test_settings_default_to_off_and_reject_nonsense(monkeypatch) -> None:
    for env in (st.MODE_ENV, st.MAX_ENV, st.RUN_QUOTA_ENV, st.RUN_PEAK_ENV, st.RESERVE_ENV):
        monkeypatch.delenv(env, raising=False)
    s = st.configured_settings()
    assert (s.mode, s.max_total, s.run_quota) == ("off", 4, {"5h": 10.0, "week": 2.0})
    monkeypatch.setenv(st.MODE_ENV, "auto")
    assert st.configured_settings().mode == "off"
    assert st.parse_max("10") == 10 and st.parse_run_quota("5h:5") == {"5h": 5.0, "week": 2.0}
    for bad in (lambda: st.parse_max("11"),
                lambda: st.parse_max("2.5"), lambda: st.parse_max("0"),
                lambda: st.parse_run_quota("day:5"), lambda: st.parse_run_quota("5h:0"),
                lambda: st.parse_run_quota("5h:"), lambda: st.parse_run_quota("5h:101")):
        with pytest.raises(ValueError):
            bad()


def test_host_sample_is_read_from_proc_text() -> None:
    meminfo = ("MemTotal:        7932928 kB\nMemFree: 100 kB\nMemAvailable:    2266112 kB\n"
               "SwapTotal:       4193280 kB\nSwapFree:        2339840 kB\n")
    psi = "some avg10=1.50 avg60=3.25 avg300=0.10 total=1\nfull avg10=0 avg60=0 avg300=0 total=0\n"
    s = hs.parse_host(meminfo, psi, 4, NOW)
    assert s is not None
    assert (s.cpus, round(s.mem_total_mb), round(s.mem_available_mb), round(s.swap_used_mb),
            s.psi_memory) == (4, 7747, 2213, 1810, 3.25)
    later = "some avg10=4.00 avg60=3.00 avg300=32.00 total=1\n"  # пик прошёл, avg300 его помнит
    assert hs.parse_host(meminfo, later, 4, NOW).psi_memory == 32.0
    for unread in (None, "", "some avg10=1.00 total=1\n", "some avg60=x avg300=1 total=1\n",
                   "some avg60=nan avg300=nan total=1\n"):
        assert hs.parse_host(meminfo, unread, 4, NOW).psi_memory is None
    assert hs.parse_host(meminfo.replace("SwapFree", "Other"), psi, 4, NOW) is None
    assert hs.parse_host("MemTotal: 1 kB\n", psi, 4, NOW) is None
    assert hs.parse_host(meminfo, psi, None, NOW) is None


# --- ресурсы сервера ----------------------------------------------------------------------

def test_too_few_or_old_samples_leave_no_room() -> None:
    one = _history(_sample(timedelta(0))).view(NOW)
    plan = _plan(_member(static_parallel=2), host=one)
    assert (plan.known, plan.new, plan.limit) == (False, 0, 0)
    assert any("мало для решения" in r for r in plan.reasons)
    short = _history(*(_sample(-timedelta(seconds=s)) for s in (60, 30, 0))).view(NOW)
    assert _plan(_member(), host=short).new == 0  # три замера за минуту — тоже мало
    old = _history(*(_sample(-timedelta(minutes=m)) for m in (12, 8, 3))).view(NOW)
    plan = _plan(_member(active=1), host=old)  # замеры прервались три минуты назад
    assert (plan.known, plan.new, plan.limit) == (False, 0, 1)
    assert pl.plan_for(_member(), [], None, EMPTY, ON, NOW).new == 0


def test_the_worst_sample_of_the_window_decides() -> None:
    host = _history(_sample(-timedelta(minutes=10), avail=1500),
                    _sample(-timedelta(minutes=5), avail=7000),
                    _sample(timedelta(0), avail=7000)).view(NOW)
    assert host.mem_available_mb == 1500 and _plan(_member(), host=host).new == 0
    assert _history(_sample(-timedelta(minutes=20), avail=100)).view(NOW) is None


@pytest.mark.parametrize(("avail", "new"), [(1535, 0), (1536, 1), (2047, 1), (2048, 2)])
def test_the_first_run_also_needs_reserve_and_peak(avail, new) -> None:
    assert _plan(_member(), host=_calm(avail=avail)).new == new


def test_memory_and_cores_limit_the_host_total() -> None:
    plan = _plan(_member(), host=_calm(avail=6000))
    # память: (6000-1024)//512 = 9; ядра: 4-1 = 3
    assert (plan.known, plan.limit) == (True, 3)
    # занятое место держит полный пик
    assert _plan(_member(active=2), host=_calm(avail=6000)).new == 1
    small = _member(account=_account(used5=0))
    small.last_capacity = _cap(free=12, slots=12, account=small.last_account)
    ten = _plan(small, host=_calm(avail=30000, cpus=12),
                settings=replace(ON, run_peak_mb=512, run_quota={"5h": 5.0, "week": 2.0}))
    assert ten.limit == 10  # мелкие задачи на большом сервере — до потолка


@pytest.mark.parametrize("kw", [{"psi": 12.0}, {"swap": 2600}])
def test_pressure_or_full_swap_stops_new_runs_but_not_running_ones(kw) -> None:
    plan = _plan(_member(active=2), host=_calm(**kw))
    assert (plan.new, plan.limit, plan.known) == (0, 2, True)
    assert _plan(_member(), host=_calm(**kw)).limit == 0


@pytest.mark.parametrize(("kw", "why"), [
    ({"swap": 2642}, "swap заполнен"), ({"psi": 32.0}, "давление памяти")])
def test_swap_or_pressure_stops_new_runs_with_enough_memory(kw, why) -> None:
    assert _plan(_member(), host=_calm(avail=1600)).new == 1  # памяти на прогон хватает
    plan = _plan(_member(active=1), host=_calm(avail=30000, **kw))
    assert (plan.new, plan.limit, plan.known) == (0, 1, True)  # идущий прогон не трогаем
    assert any(why in reason for reason in plan.reasons)


def test_the_state_right_after_a_rollout_allows_no_new_run() -> None:
    """Замер сервера 23.12 14:02:48 UTC, через две минуты после выпуска: памяти на прогон хватает,
    swap занят на 64,5 % и растёт, давление спадает."""
    meminfo = "".join(f"{key}: {mb * 1024} kB\n" for key, mb in (
        ("MemTotal", 7747), ("MemAvailable", 2975), ("SwapTotal", 4095), ("SwapFree", 4095 - 2642)))
    psi = "some avg10=4.00 avg60=16.00 avg300=32.00 total=1\n"

    def host(pressure: str) -> hs.HostView:
        return _history(*(hs.parse_host(meminfo, pressure, 4, NOW - timedelta(minutes=m))
                          for m in (4, 2, 0))).view(NOW)

    assert _plan(_member(), host=host(psi)).new == 0
    calm = "some avg10=0.00 avg60=0.00 avg300=0.00 total=1\n"  # одного swap достаточно
    plan = _plan(_member(active=1), host=host(calm))
    assert (plan.new, plan.limit, plan.known) == (0, 1, True)
    assert any("swap заполнен" in reason for reason in plan.reasons)


@pytest.mark.parametrize("avail", [822, 1064, 30000])  # 30000: и одного swap достаточно
def test_the_state_during_a_rollout_allows_no_new_run(avail) -> None:
    """Замер сервера 23.12 15:07–15:09 UTC, выпуск ещё шёл: доступно 822–1064 МБ, swap 3904–4095
    из 4095 МБ. Из давления записан только avg10 (20–58 %), расчёт его не читает: здесь PSI тихий."""
    def view(now: datetime, psi: float | None = 0.0) -> hs.HostView:
        return _history(*(_sample(-timedelta(minutes=m), avail=avail, swap=swap, psi=psi)
                          for m, swap in ((2, 3904), (1, 4000), (0, 4095)))).view(now)

    plan = _plan(_member(active=1), host=view(NOW))
    assert (plan.new, plan.limit, plan.known) == (0, 1, True)  # идущий прогон доводится
    for unusable in (view(NOW, None), view(NOW + hs.HOST_FRESH + timedelta(seconds=1))):
        plan = _plan(_member(), host=unusable)  # давление не прочиталось; последний замер устарел
        assert (plan.new, plan.known) == (0, False)


def test_unread_pressure_means_no_new_run() -> None:
    plan = _plan(_member(active=1), host=_calm(psi=None))
    assert (plan.known, plan.new, plan.limit) == (False, 0, 1)
    host = _history(_sample(-timedelta(minutes=6)), _sample(-timedelta(minutes=3), psi=None),
                    _sample(timedelta(0))).view(NOW)
    assert _plan(_member(), host=host).new == 0


@pytest.mark.parametrize("unread", [None, _sample(timedelta(0), avail=30000, cpus=16, psi=None)])
def test_an_unread_host_forgets_the_earlier_samples(unread) -> None:
    board = _board("on", [*_three(), unread])
    board.load = EMPTY
    for _ in range(3):
        board.sample(force=True)
    assert board.limit(_member()) == 7
    board.sample(force=True)
    assert board.history.view(NOW) is None and board.limit(_member()) == 0


def test_growing_swap_stops_new_runs() -> None:
    host = _history(_sample(-timedelta(minutes=6), swap=500), _sample(-timedelta(minutes=3), swap=700),
                    _sample(timedelta(0), swap=900)).view(NOW)
    assert host.swap_growth_mb == 400 and _plan(_member(), host=host).limit == 0


# --- лимиты подписки ----------------------------------------------------------------------

@pytest.mark.parametrize(("used5", "usedw", "new"), [
    (85, 10, 1),      # после прогона остаётся ровно 5 %
    (85.1, 10, 0),    # осталось бы 4,9 %
    (60, 10, 3),      # 40 → 30 → 20 → 10, четвёртый оставил бы 0
    (10, 93, 1),      # недельное окно: 7 % минус оценка 2 %
    (10, 93.1, 0), (100, 10, 0), (120, 10, 0),
])
def test_five_percent_stays_after_every_new_run(used5, usedw, new) -> None:
    plan = _plan(_member(account=_account(used5, usedw)), host=_calm(**BIG))
    assert (plan.new, plan.known) == (new, True)


def test_five_percent_counts_after_existing_reservations() -> None:
    assert _plan(_member(active=1, account=_account(75)), host=_calm(**BIG)).new == 1
    assert _plan(_member(active=1, account=_account(75.1)), host=_calm(**BIG)).new == 0
    held = Load(held=("broker-claude",))  # в памяти прогона нет: процесс перезапущен
    assert _plan(_member(account=_account(75.1)), host=_calm(**BIG), load=held).new == 0


def test_the_estimate_must_fit_as_well() -> None:
    dear = replace(ON, run_quota={"5h": 20.0, "week": 2.0})
    assert _plan(_member(account=_account(75)), host=_calm(**BIG), settings=dear).new == 1
    assert _plan(_member(account=_account(75.1)), host=_calm(**BIG), settings=dear).new == 0


def test_a_run_ended_after_the_measurement_still_holds_its_share() -> None:
    m = _member(account=_account(75.1))  # замер был 5 минут назад
    after = Load(finished=(("broker-claude", NOW - timedelta(minutes=1)),))
    before = Load(finished=(("broker-claude", NOW - timedelta(minutes=9)),))
    assert _plan(m, host=_calm(**BIG), load=after).new == 0
    assert _plan(m, host=_calm(**BIG), load=before).new == 1


def test_one_account_is_shared_and_the_same_name_elsewhere_is_not() -> None:
    a = _member(principal="broker-claude", active=1, account=_account(used5=60))
    b = _member(principal="broker-claude2", account=_account(used5=60))
    other = _member(principal="broker-codex", login=CODEX, account=_account(used5=60))
    everyone = [a, b, other]
    assert _plan(b, everyone, host=_calm(**BIG)).new == 2
    assert _plan(other, everyone, host=_calm(**BIG)).new == 3  # тоже owner, но у Codex
    # чья подписка у снятого исполнителя, неизвестно: его прогон держит место у всех
    gone = Load(held=("broker-claude", "broker-gone"))
    assert _plan(b, everyone, host=_calm(**BIG), load=gone).new == 1
    assert _plan(other, everyone, host=_calm(**BIG), load=gone).new == 2


@pytest.mark.parametrize(("account", "state"), [
    (None, "unknown"),
    (BrokerAccount("owner", None, (), "login_unconfirmed"), "unknown"),
    (BrokerAccount("owner", "Max", (), fingerprint=MARK), "unknown"),  # причину брокер не назвал
    (_account(account_id="claude-2"), "conflict"),            # ответ за другую учётку
    (_account(measured=timedelta(hours=1)), "conflict"),      # замер из будущего
])
def test_unknown_or_conflicting_quota_means_no_new_run(account, state) -> None:
    idle, busy = _member(static_parallel=2), _member(static_parallel=2, active=1)
    idle.last_account = busy.last_account = account
    assert _view(account).state == state
    for m, limit in ((idle, 0), (busy, 1)):  # идущий прогон доводится
        plan = _plan(m, host=_calm(**BIG))
        assert (plan.known, plan.new, plan.limit) == (False, 0, limit)


@pytest.mark.parametrize(("used5", "usedw", "hours", "new"), [
    (60, 10, 1, 3),       # брокер давно не мерил, но места было достаточно
    (60, 10, 30, 3),
    (85.1, 10, 1, 0),     # и в последнем замере места уже не было
    (10, 93.1, 1, 0), (100, 10, 1, 0),
])
def test_an_old_measurement_stops_new_runs_only_if_it_had_no_room(used5, usedw, hours, new) -> None:
    account = _account(used5, usedw, measured=-timedelta(hours=hours))
    assert _view(account).state == "stale"
    # прогоны после замера не вычитаются: иначе старый замер сам дошёл бы до отказа
    ran = Load(held=("broker-claude",), finished=(("broker-claude", NOW - timedelta(minutes=1)),) * 9)
    plan = _plan(_member(account=account), host=_calm(**BIG), load=ran)
    assert (plan.new, plan.known) == (new, True)
    assert "последний известный" in plan.text()


@pytest.mark.parametrize(("account", "new"), [
    (BrokerAccount("owner", "Max", (), "not_measured", fingerprint=MARK), 1),  # неделя сброшена
    (BrokerAccount("owner", "Max", (), "not_measured"), 1),                    # замера ещё не было
    (BrokerAccount("owner", "Max", (), "provider_no_data", fingerprint=MARK), 1),
    (replace(_account(), quota_windows=_account(usedw=10).quota_windows[1:]), 8),  # сброшено 5h
    (replace(_account(), quota_windows=_account(usedw=93.1).quota_windows[1:]), 0),
])
def test_a_confirmed_login_without_a_measurement_gets_a_run(account, new) -> None:
    assert _view(account).state == "unmeasured"
    plan = _plan(_member(account=account), host=_calm(**BIG))
    assert (plan.new, plan.known) == (new, True)


def test_an_old_answer_without_a_measurement_proves_no_login() -> None:
    for mark in (MARK, None):
        m = _member(account=BrokerAccount("owner", "Max", (), "not_measured", fingerprint=mark))
        m.capacity_at = NOW - CAPACITY_FRESH - timedelta(seconds=1)
        assert _plan(m, host=_calm(**BIG)).new == 0


def _one_old(old: str, used5: float, usedw: float) -> BrokerAccount:
    fresh, late = _account(used5, usedw), _account(used5, usedw, measured=-timedelta(hours=1))
    return replace(fresh, quota_windows=tuple(
        b if b.window == old else a for a, b in zip(fresh.quota_windows, late.quota_windows, strict=True)))


@pytest.mark.parametrize(("account", "new"), [
    (_one_old("5h", 0, 92), 0),      # неделя: 8 - 4 = 4 %, а нужно 7 %
    (_one_old("5h", 0, 89), 1),      # неделя: 11 - 4 = 7 %
    (_one_old("5h", 86, 10), 0),     # в старом окне места не было и без удержаний
    (_one_old("week", 65, 92), 1),   # 5h: 35 - 20 = 15 %; старая неделя без удержаний 8 %
    (_one_old("week", 65.1, 92), 0),
    (replace(_account(), quota_windows=_account(usedw=92).quota_windows[1:]), 0),  # 5h не измерено
])
def test_a_fresh_window_keeps_its_reservations_next_to_an_old_one(account, new) -> None:
    held = Load(held=("broker-claude",) * 2)
    ended = Load(finished=(("broker-claude", NOW - timedelta(minutes=1)),) * 2)
    for load in (held, ended):
        plan = _plan(_member(account=account), host=_calm(**BIG), load=load)
        assert (plan.new, plan.known) == (new, True)


def test_a_window_that_was_reset_since_the_measurement_is_free() -> None:
    account = _account(100, resets=-timedelta(minutes=1))
    assert (_view(account).state, _view(account).used["5h"]) == ("stale", 0.0)
    assert _plan(_member(account=account), host=_calm(**BIG)).new > 0


def _without_5h(at: timedelta = -timedelta(minutes=5), usedw: float = 10) -> BrokerAccount:
    return BrokerAccount("owner", "Max", (_account(usedw=usedw).quota_windows[1],),
                         absent_windows=(BrokerAbsentWindow("5h", _iso(at)),),
                         fingerprint=MARK)


def test_a_window_the_provider_says_does_not_exist_is_not_a_limit() -> None:
    view = _view(_without_5h())
    assert (view.state, view.used) == ("ok", {"week": 10.0}) and "5h у подписки нет" in view.reason
    assert _plan(_member(account=_without_5h(usedw=93)), host=_calm(**BIG)).new == 1
    assert _plan(_member(account=_without_5h(usedw=93.1)), host=_calm(**BIG)).new == 0


@pytest.mark.parametrize(("account", "state"), [
    (_without_5h(timedelta(hours=1)), "conflict"),
    (replace(_account(), absent_windows=_without_5h().absent_windows), "conflict"),  # и есть, и нет
    (BrokerAccount("owner", "Max", absent_windows=tuple(
        BrokerAbsentWindow(name, _iso(timedelta(0))) for name in ("5h", "week")),
        fingerprint=MARK), "unknown"),
])
def test_an_absent_window_never_hides_an_unknown_limit(account, state) -> None:
    assert _view(account).state == state
    assert _plan(_member(account=account), host=_calm(**BIG)).new == 0


def test_a_measured_window_outweighs_an_answer_that_it_does_not_exist() -> None:
    measured = _account(used5=95)  # тот же момент, что у _without_5h()
    assert _view(_without_5h(), measured).state == "conflict"
    later = _account(used5=95, measured=-timedelta(minutes=1))
    assert _view(_without_5h(), later).used["5h"] == 95
    gone = _without_5h(-timedelta(minutes=1))
    assert _view(measured, gone).used["5h"] == 95  # строже — измеренное окно


def test_an_old_capacity_answer_is_unknown() -> None:
    for at, new in ((NOW - timedelta(seconds=59), 1), (NOW - timedelta(seconds=61), 0), (None, 0)):
        plan = _plan(_member(capacity_at=at), host=_calm(avail=1600))
        assert (plan.new, plan.known) == (new, new == 1)


def test_two_readings_of_one_moment_must_agree() -> None:
    a = _member(principal="broker-claude", account=_account(used5=20))
    b = _member(principal="broker-claude2", account=_account(used5=60))
    assert _view(a.last_account, b.last_account).state == "conflict"
    assert _plan(a, [a, b], host=_calm(**BIG)).new == 0
    view = _view(a.last_account, a.last_account)
    assert (view.state, view.used["5h"]) == ("ok", 20.0)
    b.last_account = _account(used5=60, measured=-timedelta(minutes=1))  # больше израсходовано
    view = _view(b.last_account, a.last_account)
    assert (view.state, view.used["5h"], view.measured_at) == (
        "ok", 60.0, NOW - timedelta(minutes=1))


def test_after_the_reset_a_fresh_measurement_scales_again() -> None:
    m = _member(account=_account(used5=95))
    assert _plan(m).new == 0
    m.last_account = _account(used5=3, measured=-timedelta(minutes=1), resets=timedelta(hours=5))
    assert _plan(m).new == 3  # ограничивают ядра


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
    assert (_plan(unknown).known, _plan(unknown).new) == (False, 0)
    unread = _plan(_member(), load=None)
    assert (unread.known, unread.new) == (False, 0)


def test_total_ceiling_covers_all_executors_of_the_server() -> None:
    a = _member(principal="broker-claude", active=2)
    b = _member(principal="broker-codex", login=CODEX, active=1)
    assert _plan(b, [a, b], host=_calm(**BIG), settings=replace(ON, max_total=3)).new == 0
    assert _plan(b, [a, b], host=_calm(**BIG), settings=replace(ON, max_total=5)).new == 2


def test_shrinking_never_cuts_running_work() -> None:
    m = _member(active=3, account=_account(used5=88))
    plan = _plan(m)
    assert (plan.limit, plan.new) == (3, 0)  # идущие доводятся, новых нет
    m.active = 1  # два закончились
    assert _plan(m).limit == 1


# --- режимы ---------------------------------------------------------------------------

def _board(mode: str, samples=(), load: Load | None = EMPTY) -> sc.ScaleBoard:
    source = iter(samples)

    async def reader(since: datetime) -> Load:
        assert since == NOW - QUOTA_STALE
        if load is None:
            raise OSError("no database")
        return load

    return sc.ScaleBoard(replace(ON, mode=mode), sampler=lambda: next(source),
                         clock=lambda: NOW, reader=reader)


def _three():
    return [_sample(-timedelta(minutes=m), avail=30000, cpus=16) for m in (6, 3, 0)]


@pytest.mark.asyncio
async def test_off_and_shadow_keep_the_static_number(caplog) -> None:
    m = _member(static_parallel=1)
    off = _board("off", _three())
    off.sample(force=True)
    await off.refresh(force=True)
    assert off.limit(m) == 1 and off.history.view(NOW) is None and off.load is None
    shadow = _board("shadow", _three())
    shadow.join(m)
    for _ in range(3):
        shadow.sample(force=True)
    await shadow.refresh(force=True)
    with caplog.at_level(logging.INFO, logger=sc.__name__):
        assert shadow.limit(m) == 1  # работает прежнее /n
        shadow.limit(m)
        m.last_account = None
        assert shadow.limit(m) == 1  # лимиты неизвестны: shadow это только пишет
    lines = [r.message for r in caplog.records if "broker scale shadow" in r.message]
    assert len(lines) == 2 and "N=7" in lines[0] and "N=0" in lines[1]  # пишет только смену
    for board in (off, shadow):
        async with board.admission(m) as room:
            assert room == UNGATED
        assert not board.gated and not board.resumes(m.principal)


@pytest.mark.asyncio
async def test_on_decides_by_the_plan_and_fails_closed(sqlite_db) -> None:
    m = _member(static_parallel=1)
    on = _board("on", _three())
    on.join(m)
    assert on.limit(m) == 0  # ни замеров, ни резервов ещё нет
    for _ in range(3):
        on.sample(force=True)
    async with on.admission(m) as room:
        assert room == Admission(fresh=True, again=frozenset())
    assert on.limit(m) == 7
    m.last_account = None
    async with on.admission(m) as room:
        assert room == Admission(fresh=False, again=frozenset())
    unread = _board("on", _three(), load=None)
    for _ in range(3):
        unread.sample(force=True)
    async with unread.admission(_member()) as room:
        assert room == NO_ROOM_LEFT
    assert unread.limit(_member()) == 0


def test_a_failing_sampler_does_not_break_the_tick() -> None:
    def boom():
        raise OSError("no proc")

    board = sc.ScaleBoard(ON, sampler=boom, clock=lambda: NOW)
    board.load = EMPTY
    board.sample(force=True)
    assert board.limit(_member(static_parallel=1)) == 0  # замеров нет — новых прогонов нет
    assert board.limit(_member(static_parallel=1, active=1)) == 1
