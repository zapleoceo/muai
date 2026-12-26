"""Записи расчёта `broker scale` в базе (broker_scale_log.py, таблица office_broker_scale_log):
при смене решения, не реже раза в 15 минут, ничего при off, сбой базы не мешает, уборка 30 дней."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import pytest
from office_e4_synthetic import SyntheticAccess
from sqlalchemy import select
from test_office_broker_scale import EMPTY, NOW, ON, _member, _sample
from vera_shared.db.models_office_broker_scale import OfficeBrokerScaleLogRow
from vera_shared.office.executors import broker_scale_log as bl
from vera_shared.office.executors.broker_runner import BrokerExecutors
from vera_shared.office.executors.broker_scale import ScaleBoard
from vera_shared.office.executors.broker_scale_settings import ScaleSettings

ROW = OfficeBrokerScaleLogRow


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self):
        return self.now


class Writer:
    def __init__(self, fail: bool = False) -> None:
        self.rows: list[bl.ScaleRecord] = []
        self.calls = 0
        self.fail = fail

    async def __call__(self, records, now) -> None:
        self.calls += 1
        if self.fail:
            raise OSError("no database")
        self.rows.extend(records)


def _board(mode: str, writer, clock: Clock, *, host: bool = False) -> ScaleBoard:
    samples = iter([_sample(-timedelta(minutes=m), avail=30000, cpus=16) for m in (6, 3, 0)])

    async def reader(since):
        return EMPTY

    board = ScaleBoard(ScaleSettings(mode=mode, max_total=ON.max_total),
                       sampler=(lambda: next(samples)) if host else (lambda: None),
                       clock=clock, reader=reader, journal=bl.ScaleJournal(writer))
    board.load = EMPTY
    if host:
        for _ in range(3):
            board.sample(force=True)
    return board


@pytest.mark.asyncio
async def test_a_changed_decision_is_written_with_memory_and_quota() -> None:
    writer, m = Writer(), _member()
    board = _board("shadow", writer, Clock(), host=True)
    board.join(m)
    assert board.limit(m) == 1  # shadow: работает /n
    board.limit(m)  # то же решение — второй строки нет
    await board.flush_log()
    (row,) = writer.rows
    assert (row.mode, row.principal, row.n_limit, row.new_runs, row.known) == (
        "shadow", "broker-claude", 7, 7, True)
    assert (row.mem_available_mb, row.swap_used_mb, row.left_5h, row.left_week) == (
        30000, 500, 80.0, 90.0)
    assert row.at == NOW and any("потолок" in r for r in row.reasons)
    m.last_account = None  # лимиты неизвестны: решение сменилось
    board.limit(m)
    await board.flush_log()
    assert [(r.n_limit, r.known, r.left_5h) for r in writer.rows[1:]] == [(0, False, None)]


@pytest.mark.asyncio
async def test_the_same_decision_is_written_again_after_fifteen_minutes() -> None:
    writer, clock, m = Writer(), Clock(), _member()
    board = _board("on", writer, clock)
    assert board.limit(m) == 0  # замеров сервера нет — новых прогонов нет
    clock.now = NOW + bl.WRITE_EVERY - timedelta(seconds=1)
    board.limit(m)
    await board.flush_log()
    assert [r.at for r in writer.rows] == [NOW]  # раньше 15 минут повтора нет
    assert writer.rows[0].mem_available_mb is None
    clock.now = NOW + bl.WRITE_EVERY
    board.limit(m)
    await board.flush_log()
    assert [r.at for r in writer.rows] == [NOW, NOW + bl.WRITE_EVERY]
    assert writer.rows[1].n_limit == writer.rows[0].n_limit


@pytest.mark.asyncio
async def test_off_writes_nothing() -> None:
    writer, m = Writer(), _member(static_parallel=2)
    board = _board("off", writer, Clock())
    assert board.limit(m) == 2
    await board.flush_log()
    assert writer.calls == 0 and board.journal.pending == ()


@pytest.mark.asyncio
async def test_a_failing_database_changes_neither_the_decision_nor_the_tick(
        caplog, monkeypatch) -> None:
    monkeypatch.delenv("OFFICE_BROKER_EXECUTORS", raising=False)
    writer, clock, m = Writer(fail=True), Clock(), _member(active=1)
    board = _board("on", writer, clock)
    runner = BrokerExecutors(lambda: None, access=SyntheticAccess(), board=board)
    assert board.limit(m) == 1
    with caplog.at_level(logging.WARNING, logger=bl.__name__):
        await runner.tick()  # сбой записи такт не срывает
    assert "log not written (OSError)" in caplog.text
    assert board.limit(m) == 1 and len(board.journal.pending) == 1  # строка ждёт базы
    clock.now = NOW + timedelta(seconds=30)
    await board.flush_log()
    assert writer.calls == 1  # повтор не раньше RETRY_AFTER
    writer.fail = False
    clock.now = NOW + bl.RETRY_AFTER
    await board.flush_log()
    assert [r.at for r in writer.rows] == [NOW] and board.journal.pending == ()


@pytest.mark.asyncio
async def test_a_hanging_database_does_not_hold_the_tick(caplog, monkeypatch) -> None:
    monkeypatch.delenv("OFFICE_BROKER_EXECUTORS", raising=False)
    monkeypatch.setattr(bl, "WRITE_TIMEOUT_S", 0.05)

    async def hanging(records, now) -> None:
        await asyncio.Event().wait()

    m = _member(active=1)
    board = _board("on", hanging, Clock())
    runner = BrokerExecutors(lambda: None, access=SyntheticAccess(), board=board)
    assert board.limit(m) == 1
    with caplog.at_level(logging.WARNING, logger=bl.__name__):
        await asyncio.wait_for(runner.tick(), 5)
    assert "log not written (TimeoutError)" in caplog.text
    assert board.limit(m) == 1 and len(board.journal.pending) == 1


@pytest.mark.asyncio
async def test_a_stopped_write_keeps_its_rows() -> None:
    started = asyncio.Event()

    async def hanging(records, now) -> None:
        started.set()
        await asyncio.Event().wait()

    board = _board("shadow", hanging, Clock())
    board.limit(_member())
    writing = asyncio.create_task(board.flush_log())
    await started.wait()
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    assert len(board.journal.pending) == 1


@pytest.mark.asyncio
async def test_only_rows_older_than_thirty_days_are_removed(sqlite_db) -> None:
    naive = NOW.replace(tzinfo=None)
    ages = (bl.KEEP + timedelta(minutes=1), bl.KEEP, bl.KEEP - timedelta(minutes=1),
            timedelta(days=1))
    async with sqlite_db() as s:
        s.add_all(ROW(at=naive - age, mode="shadow", principal="broker-codex", n_limit=1,
                      new_runs=0, known=False, reasons=[]) for age in ages)
    board = ScaleBoard(ScaleSettings(mode="shadow"), sampler=lambda: None,
                       clock=lambda: NOW)
    board.load = EMPTY
    board.limit(_member())  # запись идёт настоящим write_scale_records
    await board.flush_log()
    async with sqlite_db() as s:
        rows = (await s.scalars(select(ROW).order_by(ROW.at))).all()
    assert [naive - r.at for r in rows] == [*ages[1:], timedelta(0)]
    assert (rows[-1].principal, rows[-1].mode, rows[-1].reasons[0]) == (
        "broker-claude", "shadow", "потолок 4 на сервер, занято 0")
