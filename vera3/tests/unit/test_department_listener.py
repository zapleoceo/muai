"""Real projections with synthetic rows only; no broker or upstream services."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from dashboard.console.department import listener, routing
from dashboard.console.department.adapters import TASK_PREFIX
from dashboard.console.studio_team import state as st
from vera_shared.db.models import EventRow, UsageLogRow
from vera_shared.db.models_room import RoomTaskEventRow

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 15, 3, 5)
OFFICE = ("office", "blocked")
VERA = ("vera", "telegram")
BROKER = ("broker", "usage")


def task(n, *, kind="blocked", **kw):
    return RoomTaskEventRow(room=kw.pop("room", "main"), task_id=kw.pop("task_id", f"t-{n}"),
                            at=NOW + timedelta(seconds=n), kind=kind, **kw)


def msg(n, source="telegram", **kw):
    return EventRow(source=source, source_event_id=f"msg-{n}", occurred_at=NOW - timedelta(hours=1),
                    received_at=NOW + timedelta(seconds=n), **kw)


def usage(n, workflow="triage"):
    return UsageLogRow(model="test", capability="chat", provider="fixture", workflow=workflow,
                       created_at=NOW + timedelta(seconds=n), tokens_in=13, key_label="private")


async def test_no_history_chronological_across_sources_and_redaction(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    async with sqlite_db() as db:
        db.add_all([msg(0), usage(0), task(0)])
    subs = {OFFICE, VERA, BROKER}
    for key in subs:
        await listener.prepare(*key)
    async with sqlite_db() as db:
        db.add_all([msg(4, content_text="text password=veryprivate " + "A" * 600,
                        transcript_text="private", metadata_={"private": "private"}),
                    task(3, text="blocked", kind="released", data={"status": "blocked"}),
                    task(2, kind="released", data={"status": "open"}), task(7, kind="claimed"),
                    task(6, task_id=TASK_PREFIX + "0" * 24), task(5, room="other"),
                    usage(1), usage(8, "vera-studio")])
    seen = []

    async def accept(*args):
        seen.append(args)

    await listener.poll(subs, accept)
    await listener.poll(subs, accept)
    assert [r[:2] for r in seen] == [BROKER, OFFICE, VERA]
    assert all(isinstance(r[2], str) for r in seen)
    assert seen[0][3]["tokens_in"] == 13
    assert seen[1][3]["task_id"] == "t-3"
    assert seen[2][3]["content_truncated"] and len(seen[2][3]["content_text"]) == 480
    assert "private" not in str(seen) and "password=[скрыто]" in str(seen)


async def test_visibility_ingestion_filters_and_late_subscription(sqlite_db, monkeypatch):
    monkeypatch.setenv("SLACK_DENY_CHANNELS", "custom")
    slack = ("vera", "slack")
    await listener.prepare(*VERA)
    async with sqlite_db() as db:
        db.add_all([msg(1, triage_status="hidden"), msg(2, metadata_={"sender_username": "leomatchbot"}),
                    msg(3, metadata_={"chat_title": "Дайвинчик"}), msg(4, "slack"), msg(5, "gmail")])
    await listener.prepare(*slack)
    async with sqlite_db() as db:
        db.add_all([msg(6, "slack", metadata_={"channel_name": "custom"}),
                    msg(7, "slack", metadata_={"channel_name": "alerts"}),
                    msg(8, "slack", metadata_={"channel_name": "alerts", "channel_kind": "im"})])
    seen = []

    async def accept(*args):
        seen.append(args)

    await listener.poll({VERA, slack}, accept)
    assert [r[:2] for r in seen] == [slack]
    await listener.poll({("vera", "gmail")}, accept)
    assert len(seen) == 1


async def test_concurrent_poll_only_one_delivery_and_failed_receipt_rolls_back(sqlite_db):
    await listener.prepare(*VERA)
    async with sqlite_db() as db:
        db.add(msg(2))

    async def fail(*args):
        await routing.accept(*args)
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        await listener.poll({VERA}, fail)
    assert not await st.rows(routing.EVENT)
    seen = []

    async def slow(*args):
        seen.append(args)
        await asyncio.sleep(0)
        await routing.accept(*args)

    await asyncio.gather(listener.poll({VERA}, slow), listener.poll({VERA}, slow))
    assert len(seen) == len(await st.rows(routing.EVENT)) == 1


async def test_paging_same_time_backdated_and_later_id(sqlite_db, monkeypatch):
    monkeypatch.setattr(listener, "BATCH", 2)
    await listener.prepare(*BROKER)
    await listener.prepare(*VERA)
    async with sqlite_db() as db:
        db.add_all([usage(6), usage(2), usage(2), usage(3), msg(1), msg(4)])
    seen = []

    async def accept(*args):
        seen.append((args[0], args[2], args[3]["at"]))

    await listener.poll({BROKER, VERA}, accept)
    async with sqlite_db() as db:
        db.add(usage(8))
    for _ in range(5):
        await listener.poll({BROKER, VERA}, accept)
    assert len(seen) == len(set(seen)) == 7
    assert [int(r[2][-3:-1]) for r in seen] == [1, 2, 2, 3, 4, 6, 8]


async def test_writer_delay_no_overtake_and_restart_skips_disabled_interval(sqlite_db, monkeypatch):
    await listener.prepare(*BROKER)
    async with sqlite_db() as db:
        db.add(usage(2))
    current = {"tx1"}

    async def writers(*args):
        return current

    monkeypatch.setattr(listener.repo, "writers", writers)
    await listener.poll({BROKER}, routing.accept)
    assert not await st.rows(routing.EVENT)
    current = {"tx2"}
    await listener.poll({BROKER}, routing.accept)
    assert len(await st.rows(routing.EVENT)) == 1
    async with sqlite_db() as db:
        db.add(usage(3))
    await listener.prepare(*BROKER)
    await listener.poll({BROKER}, routing.accept)
    assert len(await st.rows(routing.EVENT)) == 1


async def test_idle_cursor_does_not_reload_history_or_probe_locks(sqlite_db, monkeypatch):
    await listener.prepare(*VERA)

    async def unexpected(*args):
        pytest.fail("empty stream queried")

    monkeypatch.setattr(listener.repo, "page", unexpected)
    monkeypatch.setattr(listener.repo, "writers", unexpected)
    await listener.poll({VERA}, unexpected)
    await listener.poll(set(), unexpected)
    with pytest.raises(ValueError):
        await listener.prepare("vera", "unavailable")
    catalog = listener.events()
    catalog["vera"].clear()
    assert "gmail" in listener.events()["vera"]


async def test_cursor_never_stores_content_and_subscriptions_are_independent(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_ROOM", "main")
    created = ("office", "created")
    await listener.prepare(*OFFICE)
    async with sqlite_db() as db:
        db.add_all([task(1, text="example"), task(2, kind="created", text="before")])
    await listener.prepare(*created)
    async with sqlite_db() as db:
        db.add(task(3, kind="created", text="after"))
    await listener.poll({created, OFFICE}, routing.accept)
    payloads = [r["data"]["payload"] for r in await st.rows(routing.EVENT)]
    assert {p["text"] for p in payloads} == {"after", "example"}
    assert all(set(r) == {"id", "last"} for r in await st.rows(listener.CURSOR))
