"""Экраны строят только живые и недавние входы. Остальные остаются в базе, а их имена в книге имён."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import dashboard.console.mount  # noqa: F401 — экраны ссылаются друг на друга, сборка начинается с mount
import pytest
from dashboard.console import agents_screen, attention_summary, overview, registrations
from dashboard.console.finance import bybit, bybit_setup, review_queue
from sqlalchemy import true
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import (
    OfficeExecutorEventRow,
    OfficeExecutorRow,
)
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import live_signal
from vera_shared.office.name_book import executor_names, name_key
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def login(ident, principal, days, now, session=None, **info):
    return RoomLeaseInstanceRow(instance_id=ident, principal=principal, epoch=1, secret_sha256="0" * 64, label=f"{ident}: Разбор",
                                client_info={"session": session or ident, **info}, last_seen_at=now - timedelta(days=days))


async def shown(now):
    async with get_session() as s:
        return {row.session_name for row in await registrations.registrations(s, now)}


async def seed(db, now):
    beat = {live_signal.KEY: {"beat": now.isoformat(), "state": "free"}}
    async with db() as s:
        s.add_all([login("fresh", "claude", 6, now), login("old", "claude", 8, now), login("run", "broker-codex", .5, now),
                   login("old-run", "broker-codex", 2, now), login("leased", "broker-codex", 30, now),
                   login("leased-by-session", "claude", 30, now), login("reported", "claude", 30, now), login("signal", "claude", 30, now, **beat)])
        await s.flush()
        s.add(OfficeExecutorRow(executor_id="reported", principal="claude", epoch=1, runtime="Claude Code", machine="acer", last_seen_at=now))
        lease = {"room": "main", "created_by": "owner", "status": "in_progress", "lease_until": now + timedelta(hours=1)}
        s.add_all([RoomTaskRow(task_id="a", title="a", lease_holder="broker-codex", holder_instance="leased", holder_epoch=1, **lease),
                   RoomTaskRow(task_id="b", title="b", lease_holder="claude", holder_session="leased-by-session", **lease),
                   RoomTaskRow(room="main", task_id="c", title="c", created_by="owner", status="done", responsible="old")])


async def test_live_and_recent_logins_are_shown_and_old_names_stay(sqlite_db):
    now = utc_naive_now()
    await seed(sqlite_db, now)
    assert await shown(now) == {"fresh", "run", "leased", "leased-by-session", "reported", "signal"}
    async with get_session() as s:
        names = await executor_names(s, now)
        assert await s.get(RoomLeaseInstanceRow, "old") is not None
    for principal, session in (("claude", "old"), ("broker-codex", "old-run")):
        assert names[name_key(principal, session)].endswith(": Разбор") and names[session] == names[name_key(principal, session)]


async def test_overview_and_agents_share_one_running_read_and_keep_nothing(sqlite_db, monkeypatch):
    now, built = utc_naive_now(), []
    await seed(sqlite_db, now)
    real = registrations.registrations

    async def slow(s, at, desk):
        built.append(1)
        await asyncio.sleep(.2)
        return await real(s, at, desk)

    monkeypatch.setattr(registrations, "registrations", slow)
    page, screen = await asyncio.gather(overview.overview(), agents_screen.agents_screen())
    assert len(built) == 1 and len(page.registrations) == screen.counters.total == 6
    await agents_screen.agents_screen()
    assert len(built) == 2


async def test_the_desk_reads_only_whom_it_draws(sqlite_db):
    """Стол получает сессии на связи, держателей карточек и лимиты их аккаунта. От остальных остаются модели."""
    now = utc_naive_now()
    await seed(sqlite_db, now)
    async with sqlite_db() as s:
        s.add_all([login("measured", "claude", 1, now, executor_model="claude-opus-5-6"), login("here", "claude", 0, now)])
        await s.flush()
        account = {"principal": "claude", "epoch": 1, "runtime": "Claude Code", "machine": "acer",
                   "account_label": "owner@example.test", "account_provider": "anthropic"}
        limits = [{"window": "5h", "percent_used": 40, "measured_at": now.isoformat()}]
        s.add_all([OfficeExecutorRow(executor_id="measured", last_seen_at=now - timedelta(days=1), limits=limits, **account),
                   OfficeExecutorRow(executor_id="here", last_seen_at=now, **account)])
    full, desk = await overview.overview(), await overview.overview(desk=True)
    drawn = {"leased", "leased-by-session", "reported", "signal", "here"}
    assert {r.session_name for r in desk.registrations} == drawn
    assert {r.session_name for r in full.registrations} == drawn | {"fresh", "run", "measured"}
    assert {(m.session_name, m.model) for m in desk.models} == {("measured", "claude-opus-5-6")}
    assert full.models == [] and full.sla_days and not desk.sla_days
    wide, narrow = await agents_screen.agents_screen(), await agents_screen.agents_screen(desk=True)
    found = {s.session_name: a.windows for a in narrow.accounts for s in a.sessions}
    assert set(found) == drawn and found["here"][0].percent_used == 40
    assert found == {s.session_name: a.windows for a in wide.accounts for s in a.sessions if s.session_name in drawn}


async def test_the_registration_starts_at_the_first_event_of_its_epoch(sqlite_db):
    at = datetime(2026, 12, 1)
    async with sqlite_db() as s:
        s.add(login("li", "claude", 0, at))
        await s.flush()
        s.add(OfficeExecutorRow(executor_id="li", principal="claude", epoch=1, runtime="Claude Code", machine="acer"))
        await s.flush()
        s.add_all([OfficeExecutorEventRow(executor_id="li", kind=kind, at=at + timedelta(hours=n), data=data) for n, (kind, data) in
                   enumerate([("hello", {"epoch": 0}), ("state", {"epoch": 1}), ("hello", {}), ("room_report", {"epoch": 1}), ("hello", {"epoch": 1})])])
    async with get_session() as s:
        assert await agents_screen._registration_starts(s, true()) == {"li": at + timedelta(hours=3)}


async def test_the_menu_number_reads_finance_under_the_same_bybit_account(monkeypatch):
    """Разные подключения дают разный отпечаток: счётчик и карточка Финансиста пересобирали очередь друг за другом."""
    async def saved():
        return "key", "pem"

    async def counts(ready=False):
        return {"review": 1, "questions": len(bybit.account_scope()) and 2}

    monkeypatch.setattr(bybit_setup, "_read", saved)
    monkeypatch.setattr(review_queue, "counts", counts)
    assert (await attention_summary._finance())["finance"].questions == 3
