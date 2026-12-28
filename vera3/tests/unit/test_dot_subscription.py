"""The Duet → DOT wake channel, its durable reminders and owner-only readout."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard import dot_subscription as channel
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room_events import RoomEventSubscriptionRow as Subscription
from vera_shared.pult_bridge import VIA_MCP
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
DAY = timedelta(days=1)
PATH = "/console/api/dot-subscription"


async def subscribe(key: str, expires: datetime, **changes: Any) -> None:
    fields = {"id": key, "principal": "dot", "room": "main", "event_name": "message", "kinds": [],
              "expires_at": expires, "callback_url": "https://private.invalid", "encrypted_secret": "opaque"}
    async with get_session() as db:
        db.add(Subscription(**(fields | changes)))


async def notices() -> list[Message]:
    async with get_session() as db:
        return list(await db.scalars(select(Message).order_by(Message.id)))


async def test_only_room_message_subscriptions_count(sqlite_db: Any) -> None:
    later = utc_naive_now() + DAY * 2
    for index, change in enumerate([
        {"room": "elsewhere"}, {"principal": "else"}, {"event_name": "ready"},
        {"event_name": "blocker", "kinds": ["question"]}, {"event_name": "blocker"},
        {"status": "revoked"}, {"task_id": "one"}, {"expires_at": None},
    ]):
        await subscribe(str(index), later, **change)
    await channel.check_subscription()
    messages = await notices()
    assert sorted(m.to_agent for m in messages) == ["claude-duet", "dot"]
    assert all("нет действующей" in m.body and m.status == "info" for m in messages)


async def test_expiry_boundary_and_new_term(sqlite_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    # В момент тревоги часы сторожа совпадают с серверным created_at сообщения.
    now = utc_naive_now() - DAY
    monkeypatch.setattr(channel, "utc_naive_now", lambda: now)
    deadline = now + DAY
    await subscribe("carrier", deadline, event_name="blocker", kinds=["message"])
    await channel.check_subscription()
    assert not await notices()
    now += timedelta(seconds=1)
    await channel.check_subscription()
    await channel.check_subscription()
    warnings = await notices()
    assert sorted(m.to_agent for m in warnings) == ["claude-duet", "dot"]
    assert all(deadline.strftime("%d.%m.%Y %H:%M") in m.body for m in warnings)
    now = deadline
    await channel.check_subscription()
    await channel.check_subscription()
    assert len(await notices()) == 4
    await subscribe("renewal", now + DAY * 30)
    await channel.check_subscription()
    assert len(await notices()) == 4
    now += DAY * 29 + timedelta(minutes=5)
    await channel.check_subscription()
    assert len(await notices()) == 6


async def test_no_repeat_after_midnight_or_short_recovery(sqlite_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    now = utc_naive_now().replace(hour=23, minute=58)
    monkeypatch.setattr(channel, "utc_naive_now", lambda: now)
    await channel.check_subscription()
    async with get_session() as db:
        for msg in await db.scalars(select(Message)):
            msg.created_at = now
    now += timedelta(minutes=10)
    await channel.check_subscription()
    assert len(await notices()) == 2
    await subscribe("restored", now + 2 * DAY, kinds=["request"])
    assert await channel.current_deadline() == now + 2 * DAY
    async with get_session() as db:
        restored = await db.get(Subscription, "restored")
        restored.status = "revoked"
    now += timedelta(minutes=10)
    assert await channel.current_deadline() is None
    await channel.check_subscription()
    assert len(await notices()) == 2
    now += DAY
    await channel.check_subscription()
    assert len(await notices()) == 4


@pytest.mark.parametrize("prior", [False, True])
async def test_two_readers_across_midnight_before_first_write(
        sqlite_db: Any, monkeypatch: pytest.MonkeyPatch, prior: bool) -> None:
    midnight = utc_naive_now().replace(hour=0, minute=0, second=0, microsecond=0)
    if prior:
        monkeypatch.setattr(channel, "utc_naive_now", lambda: midnight - 2 * DAY)
        await channel.check_subscription()
        async with get_session() as db:
            for msg in await db.scalars(select(Message)):
                msg.created_at = midnight - 2 * DAY
    times = iter([midnight - timedelta(seconds=1), midnight + timedelta(seconds=1)])
    monkeypatch.setattr(channel, "utc_naive_now", lambda: next(times))
    original = channel.post_message

    async def before_first_write(**fields: Any) -> None:
        # Оба прохода успевают прочитать историю, затем второй записывает раньше первого.
        monkeypatch.setattr(channel, "post_message", original)
        await channel.check_subscription()
        await original(**fields)

    monkeypatch.setattr(channel, "post_message", before_first_write)
    await channel.check_subscription()
    fresh = [m.to_agent for m in await notices() if m.created_at >= midnight]
    assert sorted(fresh) == ["claude-duet", "dot"]


async def test_resume_partial_notification(sqlite_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    original = channel.post_message

    async def interrupted(**fields: Any) -> None:
        if fields["to_agent"] == "claude-duet":
            raise RuntimeError("offline")
        await original(**fields)

    with monkeypatch.context() as patch:
        patch.setattr(channel, "post_message", interrupted)
        with pytest.raises(RuntimeError, match="offline"):
            await channel.check_subscription()
    retry = AsyncMock(wraps=original)
    monkeypatch.setattr(channel, "post_message", retry)
    await channel.check_subscription()
    retry.assert_awaited_once()
    assert retry.await_args.kwargs["to_agent"] == "claude-duet"
    assert len(await notices()) == 2


async def test_latest_channel_only_and_safe_console(sqlite_db: Any) -> None:
    now = utc_naive_now()
    await subscribe("old", now + timedelta(hours=3))
    deadline = now + DAY * 7
    await subscribe("new", deadline, kinds=["info"])
    await channel.check_subscription()
    assert not await notices()
    async with client(console_app()) as c:
        assert (await c.get(PATH)).json() == {"expires_at": deadline.isoformat()}
        mark = VIA_MCP.set(True)
        try:
            assert (await c.get(PATH)).status_code == 403
        finally:
            VIA_MCP.reset(mark)
