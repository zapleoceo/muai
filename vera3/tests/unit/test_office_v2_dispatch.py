"""Офис v2 E1: расписание раундов, переключатель режима, статистика SLA, порт Router."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from vera_shared.office.dispatch.mode import DispatchModeUnsupported, dispatch_mode
from vera_shared.office.dispatch.schedule import due_at, due_rounds
from vera_shared.office.ports.executor_directory import (
    EmptyDirectory,
    ExecutorDirectory,
)
from vera_shared.office.ports.router import NoRouter, RouteContext, Router
from vera_shared.office.sla import sla_report

T0 = datetime(2026, 12, 12, 16, 0, 0)


@pytest.mark.parametrize(("elapsed", "recorded", "due"), [
    (0, set(), [1]), (4.9, {1}, []), (5, {1}, [2]), (12, set(), [1, 2, 3]),
    (15, {1, 2, 3}, [4]), (600, {1, 2, 3, 4}, []), (-1, set(), []),
])
def test_due_rounds(elapsed, recorded, due):
    assert due_rounds(T0, T0 + timedelta(seconds=elapsed), recorded) == due


def test_due_at_offsets_and_bounds():
    assert [due_at(T0, r) - T0 for r in (1, 2, 3, 4)] == [
        timedelta(seconds=s) for s in (0, 5, 10, 15)]
    for bad in (0, 5):
        with pytest.raises(ValueError):
            due_at(T0, bad)


@pytest.mark.parametrize(("raw", "mode"), [(None, "old"), ("", "old"), (" Shadow ", "shadow")])
def test_dispatch_mode(monkeypatch, raw, mode):
    if raw is None:
        monkeypatch.delenv("OFFICE_DISPATCH", raising=False)
    else:
        monkeypatch.setenv("OFFICE_DISPATCH", raw)
    assert dispatch_mode() == mode


def test_dispatch_mode_refuses_new_and_garbage(monkeypatch):
    monkeypatch.setenv("OFFICE_DISPATCH", "new")
    with pytest.raises(DispatchModeUnsupported):
        dispatch_mode()
    monkeypatch.setenv("OFFICE_DISPATCH", "live")
    with pytest.raises(ValueError):
        dispatch_mode()


def test_sla_report_counts_uncaptured_as_misses():
    r = sla_report([1.0, 3.0, 14.9, 15.0, 30.0, None, None, 2.0, 4.0, 5.0])
    assert (r.tasks, r.captured, r.uncaptured, r.within_target) == (10, 8, 2, 7)
    assert r.share_within_target == pytest.approx(0.7) and r.meets_target is False
    assert (r.p50_s, r.p90_s, r.p99_s) == (4.0, 30.0, 30.0)
    ok = sla_report([1.0] * 9 + [20.0])
    assert ok.meets_target is True and ok.p95_s == 20.0


def test_sla_report_empty_and_invalid():
    empty = sla_report([])
    assert empty.share_within_target is None and empty.meets_target is None
    assert sla_report([None]).p50_s is None
    with pytest.raises(ValueError):
        sla_report([-0.1])


@pytest.mark.asyncio
async def test_no_router_is_a_router_that_routes_nowhere():
    router = NoRouter()
    assert isinstance(router, Router)
    out = await router.decide(RouteContext("main", "t", "Vera", "default", 1), T0)
    assert (out.reason, out.executor_ids) == ("no_router", ())


@pytest.mark.asyncio
async def test_empty_directory_grants_nothing():
    directory = EmptyDirectory()
    assert isinstance(directory, ExecutorDirectory)
    assert await directory.snapshots(T0) == ()
