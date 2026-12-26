"""Доставка MCP Events на живом PostgreSQL: две копии службы не отправляют одно событие дважды.

Каждая строка бронируется FOR UPDATE SKIP LOCKED прямо перед своей попыткой, попытка
засчитывается отдельным коммитом до запроса, поэтому вторая копия не видит ни запертую, ни уже
взятую строку. Запоздалый итог попытки, чью бронь после истечения взяла новая попытка, строку и
подписку не меняет.
"""
from __future__ import annotations

import asyncio
import base64
import os
from collections import Counter
from datetime import timedelta

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from vera_mcp import events_deliver, events_net
from vera_mcp.events_deliver import deliver_due
from vera_mcp.events_subscribe import revoke_subscription
from vera_shared.crypto import encrypt
from vera_shared.db.engine import close_engine, get_engine, get_session, init_engine
from vera_shared.db.models_room_events import (
    RoomEventOutboxRow,
    RoomEventSubscriptionRow,
)
from vera_shared.timeutil import utc_naive_now

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
KEY = "unit-test-room-key-not-production-0123456789"
SECRET = "whsec_" + base64.b64encode(os.urandom(32)).decode()
PRINCIPALS = ("claude", "codex", "claude-duet")
PER_SUB = 4


@pytest_asyncio.fixture
async def outbox(monkeypatch, pg_schema_reset):
    """Три подписки по четыре события; приёмник отвечает не сразу, чтобы проходы перекрылись."""
    url = os.environ["TEST_DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("ROOM_OAUTH_KEY", KEY)
    monkeypatch.setenv("ROOM_TOKENS", "claude:room-claude-0123456789-0123456789,"
                                      "codex:room-codex-abcdefghij-abcdefghij,"
                                      "claude-duet:room-duet-0123456789-0123456789-0")
    monkeypatch.delenv("ROOM_NAMES", raising=False)
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    got: list[str] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        got.append(request.headers["webhook-id"])
        await asyncio.sleep(0.05)
        return httpx.Response(200)

    async def resolve(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(events_net.net, "resolver", resolve)
    monkeypatch.setattr(events_net.net, "transport", httpx.MockTransport(receive))
    async with get_session() as s:
        for p in PRINCIPALS:
            s.add(RoomEventSubscriptionRow(
                id=f"sub_{p}", principal=p, room="main", event_name="ready", kinds=[],
                callback_url=f"https://hooks.example.test/{p}",
                encrypted_secret=encrypt(SECRET, secret=KEY),
                expires_at=utc_naive_now() + timedelta(hours=1)))
        await s.flush()
        for p in PRINCIPALS:
            for n in range(PER_SUB):
                s.add(RoomEventOutboxRow(
                    subscription_id=f"sub_{p}", event_id=f"{p}-{n}", event_name="ready",
                    task_id=f"T{n}", body='{"name":"ready"}', source_event_id=n + 1,
                    next_attempt_at=utc_naive_now() - timedelta(seconds=1)))
    yield got
    await close_engine()


async def _rows() -> list[RoomEventOutboxRow]:
    async with get_session() as s:
        return list((await s.execute(select(RoomEventOutboxRow).order_by(RoomEventOutboxRow.id))).scalars())


async def test_two_copies_never_send_one_event_twice(outbox):
    passes = await asyncio.gather(deliver_due(), deliver_due())
    assert sum(passes) == len(PRINCIPALS) * PER_SUB
    assert Counter(outbox) == Counter({f"{p}-{n}": 1 for p in PRINCIPALS for n in range(PER_SUB)})
    assert {(r.status, r.attempts) for r in await _rows()} == {("delivered", 1)}


async def test_one_copy_keeps_the_order_of_a_subscriber(outbox):
    assert await deliver_due() == len(PRINCIPALS) * PER_SUB
    for p in PRINCIPALS:
        # Точный подписчик: начало «claude-» есть и у «claude-duet-0».
        assert [e for e in outbox if e.rpartition("-")[0] == p] == [f"{p}-{n}" for n in range(PER_SUB)]


async def test_row_locked_by_another_copy_is_skipped(outbox):
    """Пока другая копия держит замок, строка не отправляется и попытка не засчитывается."""
    async with get_engine().connect() as other:
        await other.begin()
        await other.execute(text(
            "SELECT id FROM room_event_outbox WHERE event_id = 'claude-0' FOR UPDATE"))
        assert await deliver_due() == len(PRINCIPALS) * PER_SUB - 1
        await other.rollback()
    assert "claude-0" not in outbox and len(outbox) == len(set(outbox))
    locked = next(r for r in await _rows() if r.event_id == "claude-0")
    assert (locked.status, locked.attempts) == ("pending", 0)
    assert await deliver_due() == 1
    assert outbox.count("claude-0") == 1


class _Paused:
    """Приёмник, который держит ответ на claude-0, пока тест не отпустит его с нужным кодом."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.entered, self.released, self.status = asyncio.Event(), asyncio.Event(), 200
        monkeypatch.setattr(events_net.net, "transport", httpx.MockTransport(self.receive))

    async def receive(self, request: httpx.Request) -> httpx.Response:
        if request.headers["webhook-id"] != "claude-0":
            return httpx.Response(200)
        self.entered.set()
        await self.released.wait()
        return httpx.Response(self.status)

    def release(self, status: int) -> None:
        self.status = status
        self.released.set()


async def _row(event_id: str) -> RoomEventOutboxRow:
    return next(r for r in await _rows() if r.event_id == event_id)


async def _sub_status(sub_id: str) -> str:
    async with get_session() as s:
        return (await s.get(RoomEventSubscriptionRow, sub_id)).status


@pytest.mark.parametrize("late", [200, 503, 410])
async def test_late_outcome_after_lease_expiry_leaves_the_new_attempt_alone(outbox, monkeypatch, late):
    """Бронь истекла посреди попытки, строку взяла новая попытка: старый 2xx/5xx/410 ничего не меняет."""
    paused = _Paused(monkeypatch)
    old = asyncio.create_task(deliver_due())
    await paused.entered.wait()
    first = await _row("claude-0")
    assert (first.status, first.attempts) == ("pending", 1)
    # Вторая копия службы после истечения брони: момент позже next_attempt_at старой попытки.
    again = await events_deliver._claim(first.id, first.next_attempt_at + timedelta(seconds=1))
    assert again == 2
    lease = (await _row("claude-0")).next_attempt_at
    paused.release(late)
    await old
    row = await _row("claude-0")
    assert (row.status, row.attempts, row.next_attempt_at, row.last_error) == ("pending", 2, lease, None)
    assert row.delivered_at is None
    assert await _sub_status("sub_claude") == "active"
    rest = {r.event_id: r.status for r in await _rows() if r.event_id != "claude-0"}
    assert set(rest.values()) == {"delivered"}   # и старый 410 не отозвал соседние строки
    # Итог новой попытки по-прежнему применяется: обычная доставка, повтор и допустимый отзыв.
    assert await events_deliver._settle(row.id, again, late, lease)
    row = await _row("claude-0")
    if late == 200:
        assert (row.status, row.delivered_at) == ("delivered", lease)
    elif late == 503:
        assert (row.status, row.last_error) == ("pending", "http_503")
        assert row.next_attempt_at != lease
    else:
        assert (row.status, row.last_error) == ("revoked", "http_410")
        assert await _sub_status("sub_claude") == "revoked"


async def test_late_outcome_waits_for_a_claim_in_flight_and_then_backs_off(outbox, monkeypatch):
    """Итог старой попытки ждёт замок незавершённой новой брони и после её коммита не пишется."""
    paused = _Paused(monkeypatch)
    old = asyncio.create_task(deliver_due())
    await paused.entered.wait()
    first = await _row("claude-0")
    far = first.next_attempt_at + timedelta(hours=1)
    async with get_engine().connect() as other:
        await other.begin()
        await other.execute(text(
            "UPDATE room_event_outbox SET attempts = attempts + 1, next_attempt_at = :far "
            "WHERE id = :id"), {"far": far, "id": first.id})
        paused.release(410)
        await asyncio.sleep(0.5)
        assert not old.done()   # итог стоит на замке строки, а не пишет поверх
        await other.commit()
    await old
    row = await _row("claude-0")
    assert (row.status, row.attempts, row.next_attempt_at) == ("pending", 2, far)
    assert await _sub_status("sub_claude") == "active"
    assert {r.status for r in await _rows() if r.event_id != "claude-0"} == {"delivered"}


class _Barrier:
    """Держит транзакцию сразу после её замков, пока второй сеанс не возьмёт свои или не встанет в очередь."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.held, self.go, real = 0, asyncio.Event(), events_deliver._held

        async def held(*args, **kwargs):
            row = await real(*args, **kwargs)
            self.held += 1
            await self.go.wait()
            return row

        monkeypatch.setattr(events_deliver, "_held", held)

    async def until(self, sessions: int) -> None:
        """Столько сеансов держат строку или ждут замок в самой базе."""
        async with asyncio.timeout(5), get_engine().connect() as watch:
            while self.held + await _waiting(watch) < sessions:
                await asyncio.sleep(0.01)


async def _waiting(conn) -> int:
    count = await conn.scalar(text("SELECT count(*) FROM pg_stat_activity "
                                   "WHERE datname = current_database() AND wait_event_type = 'Lock'"))
    await conn.rollback()   # иначе снимок статистики не обновится
    return count


async def _two_attempts() -> list[tuple[int, int]]:
    rows = [(await _row(f"claude-{n}")).id for n in (0, 1)]
    at = utc_naive_now()
    return [(row_id, await events_deliver._claim(row_id, at)) for row_id in rows]


async def _all_revoked() -> None:
    assert await _sub_status("sub_claude") == "revoked"
    rows = await _rows()
    assert {r.status for r in rows if r.subscription_id == "sub_claude"} == {"revoked"}
    assert {r.status for r in rows if r.subscription_id != "sub_claude"} == {"pending"}


@pytest.mark.parametrize("reason", ["gone", "not_authorised"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_two_deliveries_revoke_one_subscription_at_once(outbox, monkeypatch, reason, reverse):
    """Каждая держит свою строку и отзывает подписку вместе с чужими строками."""
    attempts = await _two_attempts()
    if reverse:
        attempts.reverse()
    monkeypatch.setattr(events_deliver, "principal_still_authorised", lambda *_: False)
    barrier, now = _Barrier(monkeypatch), utc_naive_now()
    both = asyncio.gather(*(
        events_deliver._settle(*a, 410, now) if reason == "gone" else events_deliver._prepare(*a, now)
        for a in attempts))
    await barrier.until(2)
    barrier.go.set()
    await asyncio.wait_for(both, 10)
    await _all_revoked()


async def test_unsubscribe_during_a_410(outbox, monkeypatch):
    """410 держит свою строку, отписка приходит второй."""
    [first, _] = await _two_attempts()
    barrier = _Barrier(monkeypatch)
    gone = asyncio.create_task(events_deliver._settle(*first, 410, utc_naive_now()))
    await barrier.until(1)
    left = asyncio.create_task(revoke_subscription("sub_claude"))
    await barrier.until(2)
    barrier.go.set()
    await asyncio.wait_for(asyncio.gather(gone, left), 10)
    await _all_revoked()


async def test_410_during_an_unsubscribe(outbox):
    """Отписка уже держит подписку, но ещё не дошла до строк: её два запроса идут из второго сеанса."""
    [first, _] = await _two_attempts()
    async with get_engine().connect() as other, get_engine().connect() as watch:
        await other.execute(text("UPDATE room_event_subscriptions SET status = 'revoked' WHERE id = 'sub_claude'"))
        gone = asyncio.create_task(events_deliver._settle(*first, 410, utc_naive_now()))
        async with asyncio.timeout(5):
            while not await _waiting(watch):
                await asyncio.sleep(0.01)
        await other.execute(text("UPDATE room_event_outbox SET status = 'revoked' "
                                 "WHERE subscription_id = 'sub_claude' AND status = 'pending'"))
        await other.commit()
    await asyncio.wait_for(gone, 10)
    await _all_revoked()
