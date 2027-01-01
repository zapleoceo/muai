"""MCP Events: доставка из outbox (повторы, 410/413, рестарт, отзыв, подпись на попытку)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp_events_support import (
    FakeReceiver,
    LoopClock,
    new_secret,
    open_client,
    rpc,
    subscribe_params,
)
from room_kit import ROUTING
from sqlalchemy import select
from sqlalchemy.event import listen, remove
from vera_mcp import events_deliver, events_net, room_tools
from vera_mcp.events_catalog import is_stale_event
from vera_mcp.events_deliver import MAX_ATTEMPTS, backoff_delay, deliver_due
from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_engine, get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow
from vera_shared.db.models_room_events import (
    RoomEventOutboxRow,
    RoomEventSubscriptionRow,
)
from vera_shared.room import handoff, messages, privacy, task_events, tasks
from vera_shared.room.event_outbox import enqueue_task_event
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
LATER = timedelta(hours=2)


@pytest.fixture
def receiver(monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_TOKENS", "claude:room-claude-0123456789-0123456789")
    monkeypatch.setenv("MCP_TOKENS", "owner:owner-token-0123456789-0123456789")
    monkeypatch.setenv("ROOM_OAUTH_KEY", "unit-test-room-key-not-production-0123456789")
    fake = FakeReceiver(secret=new_secret())

    async def resolve(_host: str) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(events_net.net, "resolver", resolve)
    monkeypatch.setattr(events_net.net, "transport", httpx.ASGITransport(app=fake))
    return fake


async def subscribed(fake: FakeReceiver, **kw) -> str:
    async with open_client() as c:
        res = await rpc(c, "claude", "events/subscribe", subscribe_params(fake.secret, **kw))
    return res["result"]["id"]


async def new_task(task_id: str = "T1") -> None:
    await tasks.open_task(room="main", task_id=task_id, agent="codex", title=None, paths=None)


async def rows() -> list[RoomEventOutboxRow]:
    async with get_session() as s:
        return list((await s.execute(select(RoomEventOutboxRow).order_by(RoomEventOutboxRow.id))).scalars())


async def test_delivery_is_signed_with_event_id_and_subscription_header(receiver):
    sub = await subscribed(receiver)
    await new_task()
    assert await deliver_due() == 1
    (req,) = receiver.events
    row = (await rows())[0]
    assert req["verified"] and req["headers"]["webhook-id"] == row.event_id
    assert req["headers"]["x-mcp-subscription-id"] == sub
    assert req["json"]["name"] == "ready" and req["json"]["data"]["task_id"] == "T1"
    assert row.status == "delivered"


async def test_c6_unique_event_per_subscription(receiver):
    await subscribed(receiver)
    await new_task()
    async with get_session() as s:
        event = (await s.execute(select(RoomTaskEventRow))).scalars().first()
        assert await enqueue_task_event(s, event) == []
    assert len(await rows()) == 1


async def test_c6_retry_keeps_webhook_id_with_fresh_valid_signature(receiver, monkeypatch):
    receiver.statuses = [500, 200]
    ticks = iter(datetime(2026, 10, 1, 12, 0, n, tzinfo=UTC) for n in range(1, 10))
    real = events_deliver.signed_headers
    monkeypatch.setattr(events_deliver, "signed_headers",
                        lambda *a: real(*a, now=next(ticks)))
    await subscribed(receiver)
    await new_task()
    await deliver_due()
    await deliver_due(now=utc_naive_now() + LATER)
    first, second = (r["headers"] for r in receiver.events)
    assert first["webhook-id"] == second["webhook-id"]
    assert first["webhook-signature"] != second["webhook-signature"]
    assert first["webhook-timestamp"] != second["webhook-timestamp"]


async def test_assigned_card_retries_one_created_event_until_delivery_before_claim(
        receiver: FakeReceiver, monkeypatch: pytest.MonkeyPatch) -> None:
    receiver.statuses = [500, 200]
    await subscribed(receiver)

    def actor(name: str) -> SimpleNamespace:
        return SimpleNamespace(request_context=SimpleNamespace(
            request=SimpleNamespace(scope={"mcp_client": name})))

    sender, worker = actor("codex"), actor("claude")
    with pytest.raises(ToolError, match="task_incomplete"):
        await room_tools.room_task_open("example", sender)
    assert await rows() == []
    routing = {**ROUTING, "priority": 0}

    async def interrupt_delivery(*args: object) -> None:
        await enqueue_task_event(*args)
        raise RuntimeError("simulated rollback")

    with monkeypatch.context() as patch:
        patch.setattr(task_events, "enqueue_task_event", interrupt_delivery)
        with pytest.raises(RuntimeError, match="simulated rollback"):
            await room_tools.room_task_open("example", sender, **routing)
    assert not (await room_tools.room_tasks())["tasks"]
    assert not (await room_tools.room_task_history("example"))["events"]
    assert await rows() == []

    opened = await room_tools.room_task_open("example", sender, **routing)
    assert opened["created"] and opened["task"]["lease_holder"] is None
    assert not (await room_tools.room_task_open("example", sender, **routing))["created"]
    pending, = await rows()
    assert await deliver_due() == 1
    retry, = await rows()
    assert (retry.status, retry.attempts) == ("pending", 1)
    assert await deliver_due(now=utc_naive_now() + LATER) == 1
    delivered, = await rows()
    assert delivered.status == "delivered" and delivered.event_id == pending.event_id
    assert len(receiver.events) == 2
    for event in receiver.events:
        assert event["verified"] and event["json"]["data"]["kind"] == "created"
        assert event["json"]["eventId"] == pending.event_id
    # A transport acknowledgment is not a lease.
    card = (await room_tools.room_task_open("example", sender))["task"]
    assert card["responsible"] == "editor" and card["priority"] == 0 and not card["lease_holder"]
    held = (await room_tools.room_task_claim("example", worker, session="editor"))["task"]
    assert (held["lease_holder"], held["holder_session"], held["fencing_token"]) == ("claude", "editor", 1)
    history = await room_tools.room_task_history("example")
    assert [event["kind"] for event in history["events"]] == ["created", "claimed"]


async def test_c7_500_is_retried_with_backoff_then_delivered(receiver):
    receiver.statuses = [500, 200]
    await subscribed(receiver)
    await new_task()
    assert await deliver_due() == 1
    row = (await rows())[0]
    assert (row.status, row.attempts, row.last_error) == ("pending", 1, "http_500")
    assert await deliver_due() == 0
    assert await deliver_due(now=utc_naive_now() + LATER) == 1
    assert (await rows())[0].status == "delivered"


async def test_c7_gives_up_after_max_attempts(receiver):
    receiver.statuses = [500]
    await subscribed(receiver)
    await new_task()
    for n in range(1, MAX_ATTEMPTS + 3):
        await deliver_due(now=utc_naive_now() + LATER * n)
    row = (await rows())[0]
    assert (row.status, row.attempts) == ("failed", MAX_ATTEMPTS)
    assert len(receiver.events) == MAX_ATTEMPTS


async def test_c7_410_revokes_subscription_without_retry(receiver):
    receiver.statuses = [410]
    sub = await subscribed(receiver)
    await new_task("T1")
    await new_task("T2")
    await deliver_due()
    async with get_session() as s:
        assert (await s.get(RoomEventSubscriptionRow, sub)).status == "revoked"
    assert {r.status for r in await rows()} == {"revoked"}
    await deliver_due(now=utc_naive_now() + LATER)
    assert len(receiver.events) == 1


async def test_c7_413_drops_event_without_retry(receiver):
    receiver.statuses = [413, 200]
    await subscribed(receiver)
    await new_task("T1")
    await new_task("T2")
    await deliver_due()
    await deliver_due(now=utc_naive_now() + LATER)
    assert [(r.task_id, r.status) for r in await rows()] == [("T1", "dropped"), ("T2", "delivered")]
    assert len(receiver.events) == 2


async def test_c8_restart_resumes_only_pending(receiver):
    receiver.statuses = [200, 500, 200]
    await subscribed(receiver)
    await new_task("T1")
    await new_task("T2")
    await deliver_due()
    assert [r.status for r in await rows()] == ["delivered", "pending"]
    await deliver_due(now=utc_naive_now() + LATER)
    assert [r.status for r in await rows()] == ["delivered", "delivered"]
    assert [r["json"]["data"]["task_id"] for r in receiver.events] == ["T1", "T2", "T2"]


async def test_c9_revision_grows_and_stale_events_are_detected(receiver):
    await subscribed(receiver, task_id="T1")
    await new_task()
    async with get_session() as s:
        await record_event(s, room="main", task_id="T1", kind="released", agent="codex")
    revisions = [json.loads(r.body)["data"]["revision"] for r in await rows()]
    assert revisions == sorted(revisions) and len(set(revisions)) == 2
    assert is_stale_event(revisions[0], revisions[1])
    assert not is_stale_event(revisions[1], revisions[1])


async def test_c10_revoked_subscription_cancels_pending(receiver):
    receiver.statuses = [200]
    sub = await subscribed(receiver)
    await new_task()
    async with open_client() as c:
        params = subscribe_params(receiver.secret)
        del params["delivery"]["secret"]
        await rpc(c, "claude", "events/unsubscribe", params)
    assert await deliver_due() == 0
    assert (await rows())[0].status == "revoked" and receiver.events == []
    assert sub


async def test_c10_expired_subscription_is_not_delivered(receiver):
    sub = await subscribed(receiver)
    await new_task()
    async with get_session() as s:
        (await s.get(RoomEventSubscriptionRow, sub)).expires_at = utc_naive_now() - timedelta(seconds=1)
    assert await deliver_due() == 1
    assert (await rows())[0].status == "revoked" and receiver.events == []


async def test_delivery_rechecks_address_and_never_logs_secret(receiver, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    await subscribed(receiver)
    await new_task()

    async def rebound(_host: str) -> list[str]:
        return ["10.0.0.5"]

    monkeypatch.setattr(events_net.net, "resolver", rebound)
    await deliver_due()
    assert (await rows())[0].last_error == "address_not_public" and receiver.events == []
    assert receiver.secret not in caplog.text and receiver.secret[6:] not in caplog.text


def test_backoff_is_bounded_and_jittered():
    delays = [backoff_delay(n, rand=lambda: 0.0) for n in range(1, 12)]
    assert delays == sorted(delays) and max(delays) <= events_deliver.MAX_DELAY_S
    assert backoff_delay(3, rand=lambda: 1.0) == 2 * backoff_delay(3, rand=lambda: 0.0)


async def _subscription(principal: str, secret: str, *, event_name: str = "ready",
                        kinds: list[str] | None = None) -> None:
    async with get_session() as s:
        s.add(RoomEventSubscriptionRow(
            id=f"sub_{principal}", principal=principal, room="main", event_name=event_name, kinds=kinds or [],
            callback_url=f"https://hooks.example.test/{principal}",
            encrypted_secret=encrypt(secret, secret=os.environ["ROOM_OAUTH_KEY"]),
            expires_at=utc_naive_now() + LATER))


async def test_subscribers_receive_events_regardless_of_card_mark(receiver, monkeypatch):
    monkeypatch.setenv("ROOM_TOKENS", "claude:room-claude-0123456789-0123456789,"
                                      "claude-duet:room-duet-0123456789-0123456789-0")
    for principal in ("claude", "claude-duet"):
        await _subscription(principal, receiver.secret)
    await tasks.open_task(room="main", task_id="closed", agent="codex", title=None, paths=None,
                          project="personal")
    assert {r.subscription_id for r in await rows()} == {"sub_claude", "sub_claude-duet"}
    await new_task("later")
    await privacy.mark_card(room="main", task_id="later", personal=True, agent="owner")
    await new_task("plain")
    await deliver_due()
    assert {(r.subscription_id, r.task_id): (r.status, r.last_error) for r in await rows()} == {
        ("sub_claude-duet", "closed"): ("delivered", None),
        ("sub_claude-duet", "later"): ("delivered", None),
        ("sub_claude", "later"): ("delivered", None),
        ("sub_claude", "closed"): ("delivered", None),
        ("sub_claude-duet", "plain"): ("delivered", None),
        ("sub_claude", "plain"): ("delivered", None)}
    told = [r["json"]["data"]["task_id"] for r in receiver.events
            if r["headers"]["x-mcp-subscription-id"] == "sub_claude"]
    assert told == ["closed", "later", "plain"]


async def _write(message_id: str, **change) -> dict:
    message, _ = await messages.post_message(**{
        "room": "main", "message_id": message_id, "from_agent": "codex", "to_agent": "claude",
        "body": "личный текст", "status": "question", **change})
    return message


async def test_addressed_message_reaches_its_recipient_without_text(receiver):
    await subscribed(receiver, name="message")
    message = await _write("m-1")
    await _write("m-1")  # an idempotent repeat is not a second event
    await deliver_due()
    [event] = receiver.events
    data = event["json"]["data"]
    assert event["verified"] and event["json"]["name"] == "message"
    assert (data["revision"], data["kind"], data["actor"]) == (message["id"], "question", "codex")
    assert "личный текст" not in event["body"].decode()


@pytest.mark.parametrize("change", [
    {"to_agent": None}, {"to_agent": "other"}, {"from_agent": "claude"}, {"status": "info"}])
async def test_message_event_skips_everyone_else(receiver, change):
    await subscribed(receiver, name="message", kind=["question"])
    await _write("m-1", **change)
    assert await rows() == []


async def test_message_event_accepts_message_statuses_only(receiver):
    async with open_client() as c:
        bad = await rpc(c, "claude", "events/subscribe",
                        subscribe_params(receiver.secret, name="message", kind=["created"]))
    assert bad["error"]["data"]["reason"] == "unknown_kind"


async def test_client_with_an_old_event_list_gets_messages_through_blocker(receiver):
    await subscribed(receiver, name="blocker", kind=["message"])
    message = await _write("m-1", status="info")
    await _write("m-2", to_agent="other")
    await new_task("t-1")
    await deliver_due()
    [event] = receiver.events
    data = event["json"]["data"]
    assert event["verified"] and event["json"]["name"] == "blocker"
    assert (data["revision"], data["kind"], data["actor"]) == (message["id"], "message", "codex")
    assert "личный текст" not in event["body"].decode()


async def test_both_message_paths_share_one_event_id(receiver):
    await subscribed(receiver, name="message")
    await subscribed(receiver, name="blocker", kind=["message"])
    await _write("m-1")
    queued = await rows()
    assert {r.event_name for r in queued} == {"message", "blocker"}
    assert len({r.event_id for r in queued}) == 1


async def test_card_offered_by_the_dispatcher_wakes_its_recipient(receiver):
    await subscribed(receiver, name="blocker", kind=["message"])
    await new_task("t-1")
    card = await tasks.claim(room="main", task_id="t-1", agent="codex", lease_seconds=600)
    offer = await handoff.offer(room="main", task_id="t-1", agent="codex", to_agent="claude",
                                fencing_token=card["fencing_token"], note="личный текст")
    await deliver_due()
    [event] = receiver.events
    assert event["verified"] and event["json"]["data"]["actor"] == "codex"
    assert event["json"]["data"]["task_id"] == "t-1" and "личный текст" not in event["body"].decode()
    async with get_session() as s:
        told = await s.get(RoomMessageRow, event["json"]["data"]["revision"])
    assert told.message_id == offer["offer_id"]


@pytest.mark.parametrize(("status", "to_agent", "woken"), [
    ("request", "claude", 1), ("info", "claude", 1), ("request", None, 0), ("request", "other", 0)])
async def test_server_message_wakes_only_its_recipient(receiver, status, to_agent, woken):
    await subscribed(receiver, name="blocker", kind=["message"])
    async with get_session() as s:
        await messages.add_message(s, room="main", message_id="srv-1", from_agent="watchdog",
                                   body="текст", to_agent=to_agent, status=status)
    assert len(await rows()) == woken


async def test_rolled_back_server_message_leaves_no_event(receiver):
    await subscribed(receiver, name="blocker", kind=["message"])
    with pytest.raises(RuntimeError):
        async with get_session() as s:
            await messages.add_message(s, room="main", message_id="srv-1", from_agent="watchdog",
                                       body="текст", to_agent="claude", status="request")
            raise RuntimeError
    assert await rows() == []


@pytest.mark.parametrize("kind", [[], ["question"]])
async def test_blocker_without_message_kind_stays_about_tasks(receiver, kind):
    await subscribed(receiver, name="blocker", kind=kind)
    await _write("m-1")
    assert await rows() == []


@pytest.mark.parametrize("name", ["ready", "result"])
async def test_only_blocker_carries_messages(receiver, name):
    async with open_client() as c:
        bad = await rpc(c, "claude", "events/subscribe",
                        subscribe_params(receiver.secret, name=name, kind=["message"]))
    assert bad["error"]["data"]["reason"] == "unknown_kind"


@pytest.mark.parametrize("sub", [{"name": "message"}, {"name": "blocker", "kind": ["message"]}])
async def test_message_on_a_personal_card_is_announced(receiver, sub):
    await subscribed(receiver, **sub)
    await tasks.open_task(room="main", task_id="closed", agent="codex", title=None, paths=None,
                          project="personal")
    await _write("m-1", task_id="closed")
    await deliver_due()
    assert [event["json"]["data"]["task_id"] for event in receiver.events] == ["closed"]


async def test_each_subscriber_receives_own_message_and_shared_blocker(receiver, monkeypatch):
    monkeypatch.setenv("ROOM_TOKENS", "dot:room-dot-0123456789-0123456789-01,"
                                      "claude:room-claude-0123456789-0123456789")
    for principal in ("dot", "claude"):
        await _subscription(principal, receiver.secret, event_name="blocker", kinds=["message", "blocked"])
    await tasks.open_task(room="main", task_id="closed", agent="codex", title=None, paths=None,
                          project="personal")
    message = await _write("m-1", task_id="closed", to_agent="dot")
    other = await _write("m-2", task_id="closed", to_agent="claude")
    async with get_session() as s:
        await record_event(s, room="main", task_id="closed", kind="blocked", agent="codex")
    await deliver_due()
    received = [(event["headers"]["x-mcp-subscription-id"], event["json"]["data"]) for event in receiver.events]
    assert sorted((sub, data["revision"]) for sub, data in received if data["kind"] == "message") == [
        ("sub_claude", other["id"]), ("sub_dot", message["id"])]
    assert sorted(sub for sub, data in received if data["kind"] == "blocked") == ["sub_claude", "sub_dot"]
    assert all("личный текст" not in event["body"].decode() for event in receiver.events)


def _slow_post(monkeypatch: pytest.MonkeyPatch, suffix: str, seen: list[int] | None = None,
               after: int = 0) -> LoopClock:
    """Адрес, оканчивающийся на suffix, не отвечает; остальные идут к FakeReceiver.

    Срок медленного выходит сразу, как только при нём доставлено `after` строк другим."""
    real = events_deliver.post_pinned
    clock = LoopClock(monkeypatch)

    async def post(url: str, addresses: list[str], **kw):
        if url.endswith(suffix):
            if seen is not None:
                seen.extend(r.attempts for r in await rows())
            while sum(r.status == "delivered" for r in await rows()) < after:
                await asyncio.sleep(0.01)
            clock.skipped += events_deliver.SUBSCRIBER_DEADLINE_S
            await asyncio.Event().wait()
        return await real(url, addresses, **kw)

    monkeypatch.setattr(events_deliver, "post_pinned", post)
    return clock


async def test_deadline_cut_counts_as_attempt_and_waits_before_retry(receiver, monkeypatch):
    await subscribed(receiver)
    await new_task()
    during: list[int] = []
    _slow_post(monkeypatch, "/cb", during)
    assert await deliver_due() == 1
    assert during == [1]  # засчитано до запроса, отдельным коммитом
    row, = await rows()
    assert (row.status, row.attempts, row.last_error) == ("pending", 1, "timeout")
    assert row.next_attempt_at > utc_naive_now()
    assert await deliver_due() == 0  # пауза, а не повтор сразу


async def test_slow_subscriber_does_not_hold_the_fast_one(receiver, monkeypatch):
    monkeypatch.setenv("ROOM_TOKENS", "claude:room-claude-0123456789-0123456789,"
                                      "claude-duet:room-duet-0123456789-0123456789-0")
    for principal in ("claude", "claude-duet"):
        await _subscription(principal, receiver.secret)
    await new_task("T1")
    await new_task("T2")
    clock = _slow_post(monkeypatch, "/claude", after=2)
    assert await deliver_due() == 3
    assert clock.skipped   # быстрый закончил, пока медленный ещё ждал ответа
    state = {(r.subscription_id, r.task_id): (r.status, r.attempts, r.last_error) for r in await rows()}
    assert state == {
        ("sub_claude-duet", "T1"): ("delivered", 1, None),
        ("sub_claude-duet", "T2"): ("delivered", 1, None),
        ("sub_claude", "T1"): ("pending", 1, "timeout"),
        ("sub_claude", "T2"): ("pending", 0, None)}  # проход до неё не дошёл: попытка не засчитана
    assert [r["json"]["data"]["task_id"] for r in receiver.events] == ["T1", "T2"]


async def _slow_then_fast(monkeypatch: pytest.MonkeyPatch, secret: str, slow_tasks: int) -> None:
    """Сначала очередь медленного claude, потом подписывается быстрый claude-duet и приходит F."""
    monkeypatch.setenv("ROOM_TOKENS", "claude:room-claude-0123456789-0123456789,"
                                      "claude-duet:room-duet-0123456789-0123456789-0")
    await _subscription("claude", secret)
    for n in range(slow_tasks):
        await new_task(f"S{n}")
    await _subscription("claude-duet", secret)
    await new_task("F")


async def test_each_subscriber_gets_its_own_portion(receiver, monkeypatch):
    """Замечание 1: limit — порция на подписчика; длинная очередь медленного не вытесняет быстрого."""
    await _slow_then_fast(monkeypatch, receiver.secret, slow_tasks=4)
    _slow_post(monkeypatch, "/claude", after=1)
    await deliver_due(limit=3)
    fast = [(r.task_id, r.status) for r in await rows() if r.subscription_id == "sub_claude-duet"]
    assert fast == [("F", "delivered")]
    assert [r["json"]["data"]["task_id"] for r in receiver.events] == ["F"]


async def test_lease_is_taken_right_before_sending(receiver, monkeypatch):
    """Замечание 2: подписчик, ждавший очереди, бронирует строку от момента отправки, не от начала прохода."""
    await _slow_then_fast(monkeypatch, receiver.secret, slow_tasks=1)
    clock = _slow_post(monkeypatch, "/claude")
    monkeypatch.setattr(events_deliver, "MAX_CONCURRENCY", 1)
    monkeypatch.setattr(events_deliver, "backoff_delay", lambda attempt, rand=None: 0.0)
    held: list[bool] = []
    slow_or_real = events_deliver.post_pinned

    async def post(url: str, addresses: list[str], **kw):
        if url.endswith("/claude-duet"):
            held.extend(r.next_attempt_at > utc_naive_now() + timedelta(seconds=clock.skipped) for r in await rows()
                        if r.subscription_id == "sub_claude-duet")
        return await slow_or_real(url, addresses, **kw)

    monkeypatch.setattr(events_deliver, "post_pinned", post)
    await deliver_due()
    assert held == [True]  # вторая копия не видит строку созревшей, пока её отправляют
    fast = [(r.status, r.attempts) for r in await rows() if r.subscription_id == "sub_claude-duet"]
    assert fast == [("delivered", 1)]


async def test_failure_in_one_attempt_spends_only_that_row(receiver, monkeypatch):
    """Замечание 3: исключение на первой строке не сжигает попытки остальных и не роняет проход."""
    await subscribed(receiver)
    for task_id in ("T1", "T2", "T3"):
        await new_task(task_id)
    real = events_deliver.check_callback_url
    calls = 0

    async def flaky(url: str) -> list[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return await real(url)

    monkeypatch.setattr(events_deliver, "check_callback_url", flaky)
    assert await deliver_due() == 3
    assert [(r.task_id, r.status, r.attempts, r.last_error) for r in await rows()] == [
        ("T1", "pending", 1, events_deliver.INTERNAL_ERROR),
        ("T2", "delivered", 1, None),
        ("T3", "delivered", 1, None)]
    assert [r["json"]["data"]["task_id"] for r in receiver.events] == ["T2", "T3"]


async def test_last_attempt_cut_by_deadline_fails_with_reason(receiver, monkeypatch):
    await subscribed(receiver)
    await new_task()
    async with get_session() as s:
        (await s.get(RoomEventOutboxRow, (await rows())[0].id)).attempts = MAX_ATTEMPTS - 1
    _slow_post(monkeypatch, "/cb")
    await deliver_due()
    row, = await rows()
    assert (row.status, row.attempts, row.last_error) == ("failed", MAX_ATTEMPTS, "timeout")
    assert await deliver_due(now=utc_naive_now() + LATER) == 0


async def test_attempt_lost_with_the_service_is_closed_not_repeated(receiver):
    await subscribed(receiver)
    await new_task()
    async with get_session() as s:
        (await s.get(RoomEventOutboxRow, (await rows())[0].id)).attempts = MAX_ATTEMPTS
    assert await deliver_due() == 0
    row, = await rows()
    assert (row.status, row.last_error) == ("failed", events_deliver.NO_OUTCOME)
    assert receiver.events == []


async def test_enqueue_reads_once_for_all_subscribers(receiver):
    selects: list[str] = []

    def count(_conn, _cursor, statement, *_rest) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    engine = get_engine().sync_engine
    await _subscription("p0", receiver.secret)
    await new_task("warm")  # кэши процесса не должны попасть в счёт
    listen(engine, "before_cursor_execute", count)
    try:
        await new_task("one")
        alone = len(selects)
        for n in range(1, 5):
            await _subscription(f"p{n}", receiver.secret)
        selects.clear()
        await new_task("many")
    finally:
        remove(engine, "before_cursor_execute", count)
    assert len(selects) == alone
    assert sum(r.task_id == "many" for r in await rows()) == 5


async def test_task_event_queued_before_the_mark_reaches_dot(receiver, monkeypatch):
    monkeypatch.setenv("ROOM_TOKENS", "dot:room-dot-0123456789-0123456789-01")
    await _subscription("dot", receiver.secret)
    await new_task("later")
    await privacy.mark_card(room="main", task_id="later", personal=True, agent="owner")
    await deliver_due()
    assert [(r.status, r.last_error) for r in await rows()] == [("delivered", None)]
