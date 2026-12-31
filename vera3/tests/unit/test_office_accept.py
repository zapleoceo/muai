"""E4 на SQLite, последовательно (гонки — в tests/integration/test_office_accept_pg.py):
офер канарейки, CAS office_accept и decline, повтор после потери ACK, снятие канарейки,
перепроверка допуска и доступа, ёмкость, истечение и следующий раунд, коды отказов MCP."""
from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from office_access_kit import PATH, REPO, answer  # noqa: E402
from office_e4_synthetic import (  # noqa: E402
    accept_offer,
    offered,
    open_task,
    ready_executor,
    router,
    set_policy,
)
from vera_shared.db import (  # noqa: F401, E402 — таблицы для sqlite_db
    models_console,
    models_office_dispatch,
    models_office_offers,
    models_office_registry,
    models_office_routing,
    models_room_lease,
)
from vera_shared.office.ports.executor import NotAllowed, OfferLost  # noqa: E402

pytestmark = pytest.mark.asyncio


@pytest.fixture
def canary(monkeypatch):
    # под нагрузкой CI решение роутера дольше боевых 0,5 с; таймаут здесь не проверяется
    monkeypatch.setattr("vera_shared.office.dispatch.shadow.ROUTER_TIMEOUT_S", 10.0)
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", " Office ,")


async def _ready(sqlite_db, max_parallel: int = 1) -> str:
    handle = await ready_executor(max_parallel=max_parallel)
    await set_policy(sqlite_db, ["claude"])
    return handle


async def test_empty_canary_makes_no_offers(sqlite_db, monkeypatch) -> None:
    from vera_shared.office.dispatch import canary as flag
    from vera_shared.office.dispatch import live

    monkeypatch.delenv("OFFICE_DISPATCH_CANARY", raising=False)
    assert flag.canary_projects() == frozenset() and not flag.is_canary("Office")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "Office, ,Вера,SIM")
    assert flag.canary_projects() == {"office", "sim"}
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "")
    assert await live.live_pass(router()) == 0


async def test_offer_reaches_wait_and_is_accepted_with_one_lease(sqlite_db, canary) -> None:
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.dispatch import live
    from vera_shared.office.registry import probing

    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "t1")
    assert await live.live_pass(router()) == 1
    assert await live.live_pass(router()) == 0  # открытый офер раунда — второго нет
    waited = await probing.office_wait("claude", handle)
    (delivered,) = waited["offers"]
    offer = await offered(sqlite_db, "t1", send=False)
    assert delivered["offer_id"] == offer.offer_id
    assert set(delivered) == {"offer_id", "offer_epoch", "expires_at"}  # непрозрачен (#8939)
    first = await accept_offer(handle, offer)
    assert (first.task_id, first.project) == ("t1", "Office")
    assert [await accept_offer(handle, offer) for _ in range(2)] == [first, first]
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        taken = await s.scalar(select(RoomTaskEventRow.data).where(
            RoomTaskEventRow.task_id == "t1", RoomTaskEventRow.kind == "claimed"))
        kinds = (await s.execute(select(RoomTaskEventRow.kind).where(
            RoomTaskEventRow.task_id == "t1"))).scalars().all()
    assert (task.status, task.lease_holder, task.fencing_token) == ("in_progress", "claude", 1)
    assert task.holder_instance == handle.split("~")[0]
    assert taken["executor_id"] == task.holder_instance  # the accounting reads the taker from here
    assert kinds.count("offer_sent") == 1 and kinds.count("offer_accepted") == 1
    assert (await probing.office_wait("claude", handle))["offers"] == []


async def test_unsuitable_session_gets_no_offer_and_accepts_none(sqlite_db, canary) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import live

    async def rename(title: str) -> None:
        async with sqlite_db() as s:
            (await s.get(RoomTaskRow, ("main", "t1"))).title = title

    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "t1")
    await rename("Собрать выпуск для Windows")
    assert await live.offer_due(router(), "main", "t1") == 0
    await rename("Поправить форму")
    offer = await offered(sqlite_db, "t1")
    await rename("Собрать выпуск для Windows")  # the request was corrected after the offer
    with pytest.raises(OfferLost, match="Windows"):
        await accept_offer(handle, offer)


async def test_stalled_delivery_reissues_on_assignment_and_reaches_real_acceptance(
    sqlite_db, canary, monkeypatch,
) -> None:
    from dashboard.console.studio_team import state as studio
    from vera_shared.db.models_console import ConsoleStudioItemRow
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
    from vera_shared.inbox import jobs
    from vera_shared.inbox.delivery import delivery
    from vera_shared.office.dispatch.accept import office_accept
    from vera_shared.office.registry import probing
    from vera_shared.office.registry.access_probes import PgAccessProbes
    from vera_shared.office.registry.access_workspaces_service import (
        WorkspaceGrant,
        register_workspace,
    )
    from vera_shared.timeutil import utc_naive_now

    monkeypatch.setenv("OFFICE_ROOM", "main")
    task_id = "stalled-delivery"
    key = ("main", task_id)
    origin = utc_naive_now() - timedelta(minutes=3)
    await open_task(sqlite_db, task_id)
    await studio.put("inbox", "config", {"enabled": True, "fast_dispatch": True})
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, key)
        task.responsible, task.auto_pickup, task.created_at = "dot", True, origin
    await studio.put(jobs.DELIVERY, "fixture", {
        "id": "fixture", "room": "main", "task": task_id, "state": "unroutable",
        "at": jobs.stamp(origin), "escalated_at": jobs.stamp(origin),
    })

    async def tick(*, missed_deadline=False):
        async with sqlite_db() as db:
            job = await db.get(ConsoleStudioItemRow, (jobs.DELIVERY, "fixture"))
            ticket = {**job.body, "fence": "fixture-fence"}
            if missed_deadline:
                ticket["deadline"] = jobs.stamp(origin)
            job.body = ticket
        await delivery.deliver(ticket)
        return await studio.find(jobs.DELIVERY, "fixture")

    first = await tick()
    assert first["state"] == "sent" and first["target"] == "dot" and "escalated_at" not in first
    assert (await tick())["state"] == "sent"
    assert (await tick(missed_deadline=True))["state"] == "escalated"
    assert (await tick())["state"] == "escalated"

    first_handle = await _ready(sqlite_db)
    assert (await tick())["state"] == "escalated"
    assert (await probing.office_wait("claude", first_handle))["offers"] == []
    await register_workspace(
        WorkspaceGrant("ws-office", "main", "Office", REPO, "claude", "acer", PATH),
        by="dima", reason="synthetic proof for unclaimed card",
    )

    async def prove_access(handle):
        now = datetime.now(UTC)
        probes = PgAccessProbes("main")
        probe = await probes.issue("claude", handle, "ws-office", "Office", now)
        await probes.answer("claude", handle, answer(probe), now)

    await prove_access(first_handle)
    assert (await tick())["state"] == "escalated"
    (waiting,) = (await probing.office_wait("claude", first_handle))["offers"]
    assert (await tick())["state"] == "offered"
    async with sqlite_db() as db:
        expired = await db.get(OfficeOfferRow, waiting["offer_id"])
        expired.expires_at = origin
    assert (await tick())["state"] == "escalated"
    assert (await tick())["state"] == "escalated"
    assert (await probing.office_wait("claude", first_handle))["offers"] == []

    next_handle = await ready_executor()
    await prove_access(next_handle)
    assert (await tick())["state"] == "escalated"
    (waiting,) = (await probing.office_wait("claude", next_handle))["offers"]
    offer_id, epoch = waiting["offer_id"], waiting["offer_epoch"]
    accepted = await office_accept("claude", next_handle, offer_id, epoch)
    assert await office_accept("claude", next_handle, offer_id, epoch) == accepted
    receipt = await tick()
    assert receipt["state"] == "accepted" and receipt["via"] == "office_accept"
    assert receipt["offer_id"] == offer_id
    async with sqlite_db() as db:
        task = await db.get(RoomTaskRow, key)
        assert task.status == "in_progress" and task.fencing_token == accepted.fencing_token
        messages = (await db.scalars(select(RoomMessageRow).where(
            RoomMessageRow.task_id == task_id))).all()
        kinds = (await db.scalars(select(RoomTaskEventRow.kind).where(
            RoomTaskEventRow.task_id == task_id))).all()
        recipients = (await db.scalars(select(OfficeOfferRow.executor_id).where(
            OfficeOfferRow.task_id == task_id))).all()
    assert len(messages) == 2
    assert kinds.count("offer_sent") == 2 and kinds.count("offer_accepted") == 1
    assert len(set(recipients)) == 2


async def test_replay_keeps_the_lease_and_a_resumed_instance_loses(sqlite_db, canary) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room.lease_instances import register_instance

    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "t1")
    offer = await offered(sqlite_db, "t1")
    first = await accept_offer(handle, offer)
    async with sqlite_db() as s:
        before = (await s.get(RoomTaskRow, ("main", "t1"))).lease_until
    assert await accept_offer(handle, offer) == first
    async with sqlite_db() as s:
        assert (await s.get(RoomTaskRow, ("main", "t1"))).lease_until == before
    resumed = (await register_instance(principal="claude", resume=handle))["instance"]
    with pytest.raises(OfferLost, match="already accepted"):
        await accept_offer(resumed, offer)


async def test_manual_claim_first_loses_the_offer_and_vice_versa(sqlite_db, canary) -> None:
    from vera_shared.room import tasks
    from vera_shared.room.task_errors import TaskBusy

    handle = await _ready(sqlite_db, max_parallel=2)
    await open_task(sqlite_db, "a")
    await open_task(sqlite_db, "b")
    offer_a, offer_b = await offered(sqlite_db, "a"), await offered(sqlite_db, "b")
    await tasks.claim(room="main", task_id="a", agent="dot", lease_seconds=600)
    with pytest.raises(OfferLost, match="task taken"):
        await accept_offer(handle, offer_a)
    await accept_offer(handle, offer_b)
    with pytest.raises(TaskBusy):
        await tasks.claim(room="main", task_id="b", agent="dot", lease_seconds=600)


async def test_canary_off_blocks_accept_before_the_offer_expires(sqlite_db, canary,
                                                                 monkeypatch) -> None:
    from vera_shared.office.registry import probing

    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "t1")
    offer = await offered(sqlite_db, "t1")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "SIM")
    assert (await probing.office_wait("claude", handle))["offers"] == []
    with pytest.raises(OfferLost, match="canary off"):
        await accept_offer(handle, offer)


async def test_capacity_and_epoch_are_rechecked_and_a_grant_blocks_nobody(sqlite_db, canary) -> None:
    from vera_shared.office.dispatch.accept import office_accept
    from vera_shared.office.routing.grants_service import set_project_grants

    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "a")
    await open_task(sqlite_db, "b")
    offer_a, offer_b = await offered(sqlite_db, "a"), await offered(sqlite_db, "b")
    with pytest.raises(OfferLost, match="epoch mismatch"):
        await accept_offer(handle, offer_a, epoch=offer_a.offer_epoch + 1)
    await set_project_grants(room="main", project="office", principals=["dot"],
                             changed_by="test", reason="другой список исполнителей")
    await office_accept("claude", handle, offer_a.offer_id, offer_a.offer_epoch)  # доступ не доказан
    with pytest.raises(NotAllowed, match="none_eligible"):  # ёмкость 1 занята
        await accept_offer(handle, offer_b)


async def test_server_executor_needs_its_grant_and_proven_access(sqlite_db, canary, monkeypatch) -> None:
    from vera_shared.office.dispatch.accept import office_accept
    from vera_shared.office.routing.grants_service import set_project_grants

    server = "broker-claude"
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{server}:primary")
    handle = await ready_executor(server)
    await set_policy(sqlite_db, [server])
    await open_task(sqlite_db, "t1")
    offer = await offered(sqlite_db, "t1")
    with pytest.raises(NotAllowed, match="none_eligible"):
        await office_accept(server, handle, offer.offer_id, offer.offer_epoch)
    await set_project_grants(room="main", project="office", principals=["claude"],
                             changed_by="test", reason="допуск снят")
    with pytest.raises(NotAllowed, match="none_eligible"):
        await accept_offer(handle, offer, server)


@pytest.mark.parametrize("server", [None, "broker-claude"])
@pytest.mark.parametrize(("used", "reserve", "taken"), [
    (94, None, True), (95, None, True), (95.5, None, False), (95.5, 4, True), (90, 11, False)])
async def test_the_reserve_from_the_studio_holds_for_a_session_and_a_server(
        sqlite_db, canary, monkeypatch, server, used, reserve, taken) -> None:
    from sqlalchemy import update
    from vera_shared.db.models_office_registry import OfficeExecutorRow
    from vera_shared.office.pick import reserve as setting
    from vera_shared.office.pick.directory import PgPickDirectory
    from vera_shared.office.pick.rank import _free

    who = server or "claude"
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{who}:primary")
    handle = await ready_executor(who)
    await set_policy(sqlite_db, [who])
    await open_task(sqlite_db, "t1")
    offer = await offered(sqlite_db, "t1")
    if reserve is not None:
        await setting.save(reserve, 0)
    window = {"window": "week", "percent_used": used, "resets_at": "2999-01-01T00:00:00+00:00"}
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).values(limits=[window]))
        await s.commit()
    if taken:
        assert (await accept_offer(handle, offer, who)).task_id == "t1"
    else:
        with pytest.raises(NotAllowed, match="none_eligible"):
            await accept_offer(handle, offer, who)
        now = datetime.now(UTC)
        found = await PgPickDirectory("main").candidates(now)
        assert found and not any(_free(one, now) for one in found)


async def test_foreign_offer_is_unknown(sqlite_db, canary) -> None:
    handle = await _ready(sqlite_db)
    other = await ready_executor()
    await open_task(sqlite_db, "t1")
    offer = await offered(sqlite_db, "t1")
    loser = other if offer.executor_id == handle.split("~")[0] else handle
    with pytest.raises(OfferLost, match="unknown offer"):
        await accept_offer(loser, offer)


async def test_expired_offer_is_lost_and_the_next_round_follows(sqlite_db, canary) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.dispatch import live

    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "t1")
    offer = await offered(sqlite_db, "t1")
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
        task.created_at -= timedelta(seconds=10)
        (await s.get(OfficeOfferRow, offer.offer_id)).expires_at = (
            task.created_at + timedelta(seconds=5))
        await s.commit()
    with pytest.raises(OfferLost, match="expired"):
        await accept_offer(handle, offer)
    assert await live.offer_due(router(), "main", "t1") == 1
    async with sqlite_db() as s:
        rounds = (await s.execute(select(OfficeOfferRow.round, OfficeOfferRow.state)
                                  .order_by(OfficeOfferRow.round))).all()
        kinds = (await s.execute(select(RoomTaskEventRow.kind))).scalars().all()
    assert [tuple(r) for r in rounds] == [(1, "expired"), (3, "sent")]
    assert kinds.count("offer_expired") == 1


async def test_decline_frees_the_round(sqlite_db, canary) -> None:
    from vera_shared.office.dispatch.accept import office_decline

    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "t1")
    offer = await offered(sqlite_db, "t1")
    assert await office_decline("claude", handle, offer.offer_id, offer.offer_epoch,
                                "busy") == "declined"
    with pytest.raises(OfferLost, match="declined"):
        await accept_offer(handle, offer)
    with pytest.raises(OfferLost):
        await office_decline("claude", handle, offer.offer_id, offer.offer_epoch, "busy")


async def test_accept_refusals_cross_the_tool_boundary_as_codes(sqlite_db, canary,
                                                                monkeypatch) -> None:
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
    from vera_mcp import office_executor_tools as tools

    monkeypatch.setattr(tools, "client_of", lambda ctx: "claude")
    monkeypatch.setenv(tools.ENV, "claude")
    server = MCPServer("e4")
    for tool in tools.EXECUTOR_TOOLS:
        server.tool()(tool)
    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "t0")
    await open_task(sqlite_db, "t1")
    first, offer = await offered(sqlite_db, "t0"), await offered(sqlite_db, "t1")
    await accept_offer(handle, first)  # ёмкость 1 занята
    for arguments, code in (
            ({"offer_id": "of_missing", "offer_epoch": 1}, "offer_lost:"),
            ({"offer_id": offer.offer_id, "offer_epoch": offer.offer_epoch}, "not_allowed:")):
        with pytest.raises(ToolError) as refused:
            await server.call_tool("office_accept", {"instance": handle, **arguments})
        assert not isinstance(refused.value, UnexpectedToolError)
        assert code in str(refused.value) and "none_eligible" not in str(refused.value)


async def test_replay_needs_the_same_epoch_a_live_lease_and_the_current_fencing(
        sqlite_db, canary) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.room import tasks
    from vera_shared.room.lease_instances import register_instance

    handle = await _ready(sqlite_db, max_parallel=2)
    await open_task(sqlite_db, "a")
    await open_task(sqlite_db, "b")
    offer_a, offer_b = await offered(sqlite_db, "a"), await offered(sqlite_db, "b")
    await accept_offer(handle, offer_a)
    with pytest.raises(OfferLost, match="already accepted"):
        await accept_offer(handle, offer_a, epoch=offer_a.offer_epoch + 1)
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "a"))).lease_until -= timedelta(hours=1)
        await s.commit()
    with pytest.raises(OfferLost, match="already accepted"):
        await accept_offer(handle, offer_a)
    await accept_offer(handle, offer_b)
    other = (await register_instance(principal="claude"))["instance"]
    await tasks.claim(room="main", task_id="b", agent="claude", lease_seconds=600,
                      instance=other, takeover=True)
    with pytest.raises(OfferLost, match="already accepted"):
        await accept_offer(handle, offer_b)


async def test_offer_stays_opaque_and_only_accept_reveals_the_task(sqlite_db,
                                                                    canary) -> None:
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.registry import probing

    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "t1")
    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "t1"))).title = "секретный заголовок"
        await s.commit()
    offer = await offered(sqlite_db, "t1")
    (seen,) = (await probing.office_wait("claude", handle))["offers"]
    assert set(seen) == {"offer_id", "offer_epoch", "expires_at"}
    assert "секретный" not in str(seen) and "Office" not in str(seen)
    got = await accept_offer(handle, offer)
    assert (got.project, got.title) == ("Office", "секретный заголовок")


async def test_rounds_follow_the_current_window_and_never_offer_expired(sqlite_db, canary, monkeypatch) -> None:
    from datetime import datetime

    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskRow
    from vera_shared.office.dispatch import live
    from vera_shared.timeutil import utc_naive_now

    start = datetime(2026, 12, 13, 12, 0, 0)
    windows = [(0, 1), (4.9, 1), (5, 2), (12, 3), (15, 4), (19.9, 4), (20, None), (300, None)]
    for second, expected in windows:
        assert live.current_round(start, start + timedelta(seconds=second)) == expected
    await _ready(sqlite_db)
    # Check the deadline at dispatch, independent of how long the subsequent DB reads take.
    now = utc_naive_now()
    monkeypatch.setattr(live, "utc_naive_now", lambda: now)
    for task_id, age in (("skipped", 7), ("late", 40)):
        await open_task(sqlite_db, task_id)
        async with sqlite_db() as s:
            (await s.get(RoomTaskRow, ("main", task_id))).created_at = now - timedelta(seconds=age)
            await s.commit()
    assert await live.offer_due(router(), "main", "skipped") == 1
    assert await live.offer_due(router(), "main", "late") == 0
    async with sqlite_db() as s:
        rows = (await s.execute(select(OfficeOfferRow))).scalars().all()
    assert [(r.task_id, r.round) for r in rows] == [("skipped", 2)]
    assert rows[0].sent_at == now
    assert rows[0].expires_at == now + timedelta(seconds=3)


async def test_old_dependency_parent_gets_one_first_offer_when_ready(sqlite_db, canary, monkeypatch) -> None:
    from vera_shared.db.models_office_offers import OfficeOfferRow
    from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
    from vera_shared.office.dispatch import live
    from vera_shared.office.pm_recovery import recover
    from vera_shared.room.source_kind import HUMAN
    from vera_shared.room.task_attention import attention_map
    from vera_shared.room.task_events import record_event
    from vera_shared.timeutil import utc_naive_now

    handle = await _ready(sqlite_db)
    await open_task(sqlite_db, "parent")
    now = utc_naive_now()
    monkeypatch.setattr(live, "utc_naive_now", lambda: now)
    key = ("main", "parent")
    async with sqlite_db() as s:
        parent = await s.get(RoomTaskRow, key)
        parent.created_at = now - timedelta(days=3)
        parent.status, parent.depends_on, parent.fencing_token = "blocked", ["child"], 1
        s.add(RoomTaskRow(room="main", task_id="child", created_by="test"))
        await record_event(s, room="main", task_id="parent", kind="released", fencing_token=1,
                           text="depends_on=child", data={"status": "blocked"})
    assert await live.live_pass(router()) == 0

    async with sqlite_db() as s:
        (await s.get(RoomTaskRow, ("main", "child"))).status = "done"
    async with sqlite_db() as s:
        parent = await s.get(RoomTaskRow, key, with_for_update=True)
        label = (await attention_map(s, [parent], utc_naive_now()))[key]
        assert await recover(s, parent, label, utc_naive_now())
        stamp = await s.scalar(select(RoomTaskEventRow.at).where(
            RoomTaskEventRow.room == "main", RoomTaskEventRow.task_id == "parent",
            RoomTaskEventRow.kind == "watchdog_action"))
    now = stamp + timedelta(seconds=1)
    assert await live.live_pass(router()) == 1
    assert await live.live_pass(router()) == 0

    offer = await offered(sqlite_db, "parent", send=False)
    assert (offer.offer_epoch, offer.round, offer.expires_at) == (1, 1, stamp + timedelta(seconds=5))
    from vera_shared.office.dispatch.accept import office_decline

    await office_decline("claude", handle, offer.offer_id, offer.offer_epoch, "busy")
    now += timedelta(seconds=30)
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="parent", kind="unblocked", agent="owner",
                           source_kind=HUMAN, fencing_token=1, at=now, data={"auto_pickup": True})
    assert await live.live_pass(router()) == 0
    async with sqlite_db() as s:
        assert list(await s.scalars(select(OfficeOfferRow.state))) == ["declined"]


async def test_rule_writes_are_versioned_with_author_and_reason(sqlite_db) -> None:
    from vera_shared.office.routing import grants_cli
    from vera_shared.office.routing.rules_service import set_routing_rule

    assert await set_routing_rule(task_type="default", candidates=["primary"],
                                  changed_by="dima", reason="старт") == 1
    assert await set_routing_rule(task_type="default", candidates=["primary", "backup"],
                                  changed_by="dima", reason="запас") == 2
    for bad in ([], ["primary", "primary"], ["unranked"], ["Bad Tier"]):
        with pytest.raises(ValueError):
            await set_routing_rule(task_type="default", candidates=bad, changed_by="dima",
                                   reason="x")
    with pytest.raises(ValueError):
        await set_routing_rule(task_type="default", candidates=["primary"], changed_by=" ",
                               reason="x")
    await grants_cli._run(grants_cli._parser().parse_args(
        ["rule", "--candidates", "primary", "--by", "dima", "--reason", "cli"]))
