"""A3: экран «Агенты» — группы по аккаунтам, пульс, паспорт, карточка диспетчера; только чтение."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from console_kit import client, console_app
from dashboard.console import agents_screen as screen
from dashboard.console.registrations import registration_reference
from sqlalchemy import select, update
from test_mcp_room_auth import _auth, _open_client, _rpc
from vera_mcp import office_executor_tools as tools
from vera_mcp.auth import CLIENT_SCOPE_KEY
from vera_mcp.office_passport_types import (
    AccountClaim,
    Hardware,
    LimitWindow,
    ModelClaim,
    WorkItem,
)
from vera_shared.db.models_inbox import InboxAttemptRow, InboxItemRow
from vera_shared.db.models_office_registry import (
    OfficeExecutorReportRow,
    OfficeExecutorRow,
)
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.room import tasks
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
RESET = datetime(2026, 12, 24, 20, tzinfo=UTC)
URL = "/console/api/agents"


def _ctx(principal: str) -> SimpleNamespace:
    request = SimpleNamespace(scope={CLIENT_SCOPE_KEY: principal})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


async def _session(label, email, *, reset=RESET, provider="anthropic", work=1):
    issued = await register_instance(principal="claude", label=label, session=f"office-{label}")
    await tools.office_hello(
        _ctx("claude"), issued["instance"], "claude-code", "acer", account="claude",
        registration_version=3, model=ModelClaim(declared="opus-5.5", effort="high"),
        plan="Max", provider_account=AccountClaim(provider=provider, label=email),
        hardware=Hardware(name="acer", os="Windows 11", ram_gb=32))
    now = datetime.now(UTC)
    await tools.office_report(
        _ctx("claude"), issued["instance"], limits_source="get_usage",
        limits=[LimitWindow(window="5-hour limit", percent_used=74, resets_at=reset, measured_at=now)],
        work=[WorkItem(task_id=f"t{i}", subagents=2) for i in range(work)])
    return issued


@pytest.fixture(autouse=True)
def _executor_tools(monkeypatch):
    monkeypatch.setenv(tools.ENV, "claude")


async def _get(path=URL, **kw):
    async with client(console_app(), **kw) as api:
        return await api.get(path)


async def test_agents_screen_owner_only(sqlite_db):
    anonymous = await _get(signed_in=False)
    assert anonymous.status_code == 401
    assert (await _get()).status_code == 200
    async with client(console_app()) as api:
        assert (await api.post(URL)).status_code == 405
        assert (await api.put(URL)).status_code == 405


async def test_external_runtime_settings_round_trip_and_registration_scope(sqlite_db, monkeypatch):
    token, other_token = "a" * 40, "b" * 40
    monkeypatch.setenv("ROOM_TOKENS", f"claude:{token},dot:{other_token}")
    first = await register_instance(principal="claude", label="Shared")
    second = await register_instance(principal="claude", label="Shared")
    settings = {"client": "codex-cli", "prompt": "local", "tools": "unavailable", "connectors": "unknown"}

    async def read_settings(issued):
        ref = registration_reference(issued["instance_id"], issued["epoch"])
        data = (await _get()).json()
        return next(session["runtime_settings"] for group in data["accounts"] for session in group["sessions"]
                    if session["reference"] == ref)

    async with _open_client() as room:
        async def report(issued, bearer=token, **extra):
            response = await room.post("/mcp", json=_rpc("tools/call", {
                "name": "room_executor_report", "arguments": {"instance": issued["instance"], **extra},
            }), headers=_auth(bearer))
            assert response.status_code == 200
            return response.json()["result"]

        reply = await report(first, runtime_settings=settings)
        assert reply["structuredContent"]["passport_receipt"]["recorded"]
        assert await read_settings(first) == settings
        assert await read_settings(second) is None
        assert (await report(first, other_token, runtime_settings=settings))["isError"]
        assert (await report(first, runtime_settings={**settings, "apply": True}))["isError"]
        assert (await report(first, runtime_settings={**settings, "prompt": "synthetic instruction"}))["isError"]
        assert await read_settings(first) == settings
        future = utc_naive_now() + timedelta(seconds=screen.STALE_AFTER_S + 1)
        with monkeypatch.context() as clock:
            clock.setattr(screen, "utc_naive_now", lambda: future)
            assert await read_settings(first) is None

        renewed = await register_instance(principal="claude", resume=first["instance"])
        assert await read_settings(renewed) is None
        assert (await report(first, runtime_settings=settings))["isError"]
        assert (await report(renewed, runtime_settings=settings))["structuredContent"]["passport_receipt"]["recorded"]
        assert await read_settings(renewed) == settings
        assert (await report(renewed))["structuredContent"]["passport_receipt"]["recorded"]
        assert await read_settings(renewed) is None


async def test_managed_services_do_not_create_fake_executor_sessions(sqlite_db, monkeypatch):
    monkeypatch.setenv("SNIFFER_OWNER_HUB_TOKEN", "private-test-grant")
    response = await _get()
    assert response.status_code == 200 and "private-test-grant" not in response.text
    data = response.json()
    managed = {a["id"]: a for a in data["managed"]}
    assert len(managed) == len(data["managed"])
    assert {k: a["queue_name"] for k, a in managed.items()} == {
        "sniffer": "agent.sniffer", "finance": "agent.office.finance", "triage": "agent.triage",
        "otk": "agent.office.qa",
        "media-vision": "agent.media-vision", "session-parser": "agent.session-parser",
    }
    assert managed["sniffer"]["name"] == "SnifferBot"
    assert managed["sniffer"]["enabled"] is None
    assert data["counters"]["total"] == 0 and data["accounts"] == []


async def test_agents_grouped_by_account_with_model_limits_state(sqlite_db):
    await _session("A", "first@example.invalid", work=2)
    await _session("B", "first@example.invalid")
    await _session("C", "second@example.invalid", provider="openai")
    body = (await _get()).json()
    keys = [g["key"] for g in body["accounts"]]
    assert sorted(keys) == ["provider:anthropic:first@example.invalid",
                            "provider:openai:second@example.invalid"]
    first = next(g for g in body["accounts"] if g["label"] == "first@example.invalid")
    assert first["plan"] == "Max" and first["limits_source"] == "get_usage"
    assert len(first["sessions"]) == 2 and first["windows"][0]["percent_used"] == 74
    assert first["windows"][0]["mismatch"] is False
    s = max(first["sessions"], key=lambda x: x["cards_in_work"])
    assert s["session_name"] == "office-A"
    assert (s["model"], s["effort"], s["machine"], s["cards_in_work"], s["subagents"]) == (
        "opus-5.5", "high", "acer", 2, 4)
    assert s["passport_complete"] is True and s["stale"] is False and s["alive"] is True
    # Рассказ сессии о своих карточках без аренды и сигнала работой не считается.
    assert body["counters"] == {"total": 3, "alive": 3, "busy": 0, "unassigned_cards": 0, "archived": 0}


async def test_reset_mismatch_between_sessions_of_one_account(sqlite_db):
    await _session("A", "same@example.invalid")
    await _session("B", "same@example.invalid", reset=RESET + timedelta(hours=1))
    group, = (await _get()).json()["accounts"]
    assert group["windows"][0]["mismatch"] is True


async def test_agents_screen_exposes_no_secrets(sqlite_db):
    issued = await register_instance(principal="claude", label="S", client_info={
        "executor_model": "opus-5.5", "token": "sk-live-SECRET123", "authorization": "Bearer abc.def"})
    await _session("T", "owner@example.invalid")
    text = (await _get()).text
    for forbidden in ("sk-live-SECRET123", "Bearer abc", issued["instance"], issued["instance_id"],
                      "token", "authorization", "handle", "client_info", "challenge"):
        assert forbidden not in text


async def test_empty_passport_is_shown_as_incomplete(sqlite_db):
    await register_instance(principal="claude", label="bare")
    group, = (await _get()).json()["accounts"]
    assert group["key"] is None and group["windows"] == []
    row, = group["sessions"]
    assert row["passport_complete"] is False and row["stale"] is True and row["reported_at"] is None
    assert row["passport_missing"] == ["model", "hardware", "account", "limits"]
    assert row["model"] is None and row["cards_in_work"] == 0


async def test_agents_screen_survives_missing_data(sqlite_db, monkeypatch):
    empty = await _get()
    body = empty.json()
    assert empty.status_code == 200 and body["accounts"] == [] and body["counters"]["total"] == 0
    d = body["dispatcher"]
    assert d["available"] is True and d["alive"] is None and d["model"] is None
    assert d["total"] == 0 and d["share_pct"] is None and d["errors"] == []

    async def broken(*_a):
        raise RuntimeError("таблицы нет")
    monkeypatch.setattr(screen, "dispatcher_card", broken)
    await _session("A", "ok@example.invalid")
    resp = await _get()
    assert resp.status_code == 200 and resp.json()["dispatcher"]["available"] is False
    assert resp.json()["counters"]["total"] == 1


async def test_malformed_self_report_does_not_break(sqlite_db):
    issued = await _session("A", "ok@example.invalid")
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == issued["instance_id"])
                        .values(work={"not": "a list"}, limits=[1, "x", {"window": 7}]))
        await s.commit()
    row = (await _get()).json()["accounts"][0]["sessions"][0]
    assert row["cards_in_work"] == 0 and row["subagents"] == 0


async def test_a_silent_client_is_offline_after_three_minutes(sqlite_db):
    issued = await _session("A", "ok@example.invalid")

    async def age(seconds):
        past = utc_naive_now() - timedelta(seconds=seconds)
        async with sqlite_db() as s:
            await s.execute(update(RoomLeaseInstanceRow).where(
                RoomLeaseInstanceRow.instance_id == issued["instance_id"]).values(last_seen_at=past))
            await s.execute(update(OfficeExecutorRow).where(
                OfficeExecutorRow.executor_id == issued["instance_id"]).values(last_seen_at=past))
            await s.commit()
        return (await _get()).json()

    session = (await age(170))["accounts"][0]["sessions"][0]
    assert session["alive"] is True and session["presence_until"]
    body = await age(181)
    session = body["accounts"][0]["sessions"][0]
    assert session["alive"] is False and session["presence_until"] is None
    assert body["counters"]["alive"] == 0 and body["counters"]["busy"] == 0


async def test_report_older_than_30_minutes_is_stale(sqlite_db):
    issued = await _session("A", "ok@example.invalid")
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorReportRow).where(
            OfficeExecutorReportRow.executor_id == issued["instance_id"])
            .values(at=utc_naive_now() - timedelta(minutes=31)))
        await s.commit()
    assert (await _get()).json()["accounts"][0]["sessions"][0]["stale"] is True


async def test_unassigned_cards_counted(sqlite_db):
    await tasks.claim(room="main", task_id="free-1", agent="x", lease_seconds=60, title="свободная")
    await tasks.release(room="main", task_id="free-1", agent="x", fencing_token=1, status="open")
    await tasks.claim(room="main", task_id="held-1", agent="y", lease_seconds=900, title="занятая")
    async with sqlite_db() as s:
        assert await s.get(RoomTaskRow, ("main", "free-1")) is not None
    assert (await _get()).json()["counters"]["unassigned_cards"] == 1


async def test_dispatcher_card_numbers(sqlite_db):
    now = utc_naive_now()
    async with sqlite_db() as s:
        def item(n, wait, status="decided"):
            return InboxItemRow(source_kind="mail", source_ref=f"r{n}", status=status,
                                received_at=now - timedelta(minutes=10),
                                decided_at=None if wait is None else
                                now - timedelta(minutes=10) + timedelta(seconds=wait))
        s.add_all([item(1, 5), item(2, 10), item(3, 40), item(4, None, "new"),
                   InboxItemRow(source_kind="mail", source_ref="fresh", status="new",
                                received_at=now - timedelta(seconds=3))])
        await s.flush()
        ids = [i.id for i in (await s.scalars(select(InboxItemRow))).all()]
        first, third = ids[0], ids[2]
        s.add_all([
            InboxAttemptRow(item_id=first, n=1, queue="q", model="m-good", outcome="ok", at=now),
            InboxAttemptRow(item_id=third, n=1, queue="q", provider="p", model="m-bad",
                            outcome="error", error_kind="timeout", at=now - timedelta(minutes=9))])
        await s.commit()
    d = (await _get()).json()["dispatcher"]
    assert d["queue"] == 2 and d["total"] == 4 and d["within"] == 2 and d["share_pct"] == 50.0
    assert d["p50_s"] == 10.0 and d["p90_s"] == 40.0
    assert d["misses"] == {"timeout": 1, "undecided": 1}
    assert d["model"] == "m-good" and d["alive"] is None and d["pulse_source"] == "inbox_attempts"
    assert [e["error_kind"] for e in d["errors"]] == ["timeout"]
    assert "outcome" not in d["errors"][0] and "error_body" not in d["errors"][0]


async def test_mixed_aware_and_naive_times_do_not_break_the_endpoint(sqlite_db):
    a = await _session("A", "same@example.invalid")
    b = await _session("B", "same@example.invalid")
    c = await _session("C", "same@example.invalid")
    windows = {
        a["instance_id"]: [{"window": "5h", "percent_used": 10, "resets_at": "2026-12-24T20:00:00+00:00",
                            "measured_at": "2026-12-19T09:00:00+00:00"}],
        b["instance_id"]: [{"window": "5h", "percent_used": 20, "resets_at": "2026-12-24T20:00:30",
                            "measured_at": "2026-12-19T09:30:00"}],
        c["instance_id"]: [{"window": "5h", "percent_used": 30, "resets_at": "2026-12-24T23:00:00+03:00",
                            "measured_at": None}, {"window": "week"}],
    }
    async with sqlite_db() as s:
        for ident, limits in windows.items():
            await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident)
                            .values(limits=limits, limits_measured_at=datetime(2026, 12, 19, 8, 0)))
        await s.commit()
    response = await _get()
    assert response.status_code == 200
    group, = response.json()["accounts"]
    five = next(w for w in group["windows"] if w["window"] == "5h")
    assert five["percent_used"] == 20 and five["mismatch"] is False
    assert any(w["window"] == "week" for w in group["windows"])


async def test_reset_mismatch_detected_across_aware_and_naive(sqlite_db):
    a = await _session("A", "same@example.invalid")
    b = await _session("B", "same@example.invalid")
    async with sqlite_db() as s:
        for ident, reset in ((a["instance_id"], "2026-12-24T20:00:00+00:00"),
                             (b["instance_id"], "2026-12-24T21:00:00")):
            await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident)
                            .values(limits=[{"window": "5h", "resets_at": reset}]))
        await s.commit()
    group, = (await _get()).json()["accounts"]
    assert group["windows"][0]["mismatch"] is True


async def test_stale_report_does_not_count_cards_in_work(sqlite_db):
    issued = await _session("A", "ok@example.invalid", work=2)
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorReportRow).where(
            OfficeExecutorReportRow.executor_id == issued["instance_id"])
            .values(at=utc_naive_now() - timedelta(minutes=45)))
        await s.commit()
    body = (await _get()).json()
    row = body["accounts"][0]["sessions"][0]
    assert row["stale"] is True and row["cards_in_work"] == 0 and row["subagents"] == 0
    assert row["presence"] == "free" and body["counters"]["busy"] == 0


async def test_report_of_previous_epoch_is_not_used(sqlite_db):
    issued = await _session("A", "ok@example.invalid")
    await register_instance(principal="claude", resume=issued["instance"])
    row = (await _get()).json()["accounts"][0]["sessions"][0]
    assert row["reported_at"] is None and row["stale"] is True and row["cards_in_work"] == 0


async def _misses(sqlite_db, attempts_by_item):
    now = utc_naive_now()
    async with sqlite_db() as s:
        items = []
        for ref, wait in (("slow", 40), ("failed", 50), ("order", 60)):
            row = InboxItemRow(source_kind="mail", source_ref=ref, status="decided",
                               received_at=now - timedelta(minutes=10),
                               decided_at=now - timedelta(minutes=10) + timedelta(seconds=wait))
            s.add(row)
            items.append(row)
        await s.flush()
        for row in items:
            for n, outcome, kind in attempts_by_item.get(row.source_ref, ()):
                s.add(InboxAttemptRow(item_id=row.id, n=n, outcome=outcome, error_kind=kind,
                                      at=now - timedelta(minutes=9)))
        await s.commit()
    return (await _get()).json()["dispatcher"]["misses"]


async def test_dispatcher_miss_reasons_slow_failed_and_first_attempt(sqlite_db):
    misses = await _misses(sqlite_db, {
        "failed": [(1, "error", None)],
        # по алфавиту раньше «auth», но первая по номеру — «timeout»
        "order": [(2, "error", "auth"), (1, "error", "timeout"), (3, "ok", None)]})
    assert misses == {"slow": 1, "failed": 1, "timeout": 1}


async def _rehello(issued, email, provider="anthropic"):
    """Повторный hello v3 после resume: новая эпоха, того же экземпляра, без нового отчёта."""
    resumed = await register_instance(principal="claude", resume=issued["instance"])
    await tools.office_hello(
        _ctx("claude"), resumed["instance"], "claude-code", "acer", account="claude",
        registration_version=3, model=ModelClaim(declared="opus-5.5", effort="high"), plan="Max",
        provider_account=AccountClaim(provider=provider, label=email),
        hardware=Hardware(name="acer", os="Windows 11", ram_gb=32))
    return resumed


async def test_reregistration_does_not_inherit_report_of_previous_registration(sqlite_db):
    issued = await _session("A", "ok@example.invalid", work=2)
    before = (await _get()).json()["accounts"][0]["sessions"][0]
    assert before["reported_at"] is not None and before["cards_in_work"] == 2
    resumed = await _rehello(issued, "ok@example.invalid")
    assert resumed["instance_id"] == issued["instance_id"]
    after = (await _get()).json()["accounts"][0]["sessions"][0]
    # реестр и экземпляр на одной эпохе, но отчёт был до новой регистрации
    assert after["reported_at"] is None and after["stale"] is True
    assert after["cards_in_work"] == 0 and after["subagents"] == 0
    assert after["passport_missing"] == ["limits"] and after["passport_complete"] is False
    await tools.office_report(
        _ctx("claude"), resumed["instance"], limits_source="get_usage",
        limits=[LimitWindow(window="5-hour limit", percent_used=5, measured_at=datetime.now(UTC))],
        work=[WorkItem(task_id="n1", subagents=1)])
    fresh = (await _get()).json()["accounts"][0]["sessions"][0]
    assert fresh["reported_at"] is not None and fresh["cards_in_work"] == 1 and fresh["stale"] is False


async def test_same_account_key_of_different_providers_is_not_merged(sqlite_db):
    a = await _session("A", "same@example.invalid", provider="anthropic")
    b = await _session("B", "same@example.invalid", provider="openai")
    async with sqlite_db() as s:
        for ident, used in ((a["instance_id"], 11), (b["instance_id"], 99)):
            await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident)
                            .values(limits=[{"window": "5h", "percent_used": used}]))
        await s.commit()
    groups = (await _get()).json()["accounts"]
    assert sorted((g["provider"], g["windows"][0]["percent_used"]) for g in groups) == [
        ("anthropic", 11), ("openai", 99)]
    assert len({g["key"] for g in groups}) == 2


async def test_current_task_is_bound_to_registration_and_redacts_private_titles(sqlite_db):
    one = await _session("Same", "one@example.invalid", work=0)
    two = await _session("Other", "two@example.invalid", work=0)
    now = utc_naive_now()
    first = registration_reference(one["instance_id"], one["epoch"])
    second = registration_reference(two["instance_id"], two["epoch"])

    async def read():
        response = await _get()
        return {row["reference"]: row["current_task"]
                for group in response.json()["accounts"] for row in group["sessions"]}

    async with sqlite_db() as db:
        await db.execute(update(RoomLeaseInstanceRow).where(RoomLeaseInstanceRow.instance_id == two["instance_id"])
                         .values(label="Same"))
        db.add_all([
            RoomTaskRow(room="main", task_id="assigned", title="Офис · Только назначенная задача",
                        project="Office", created_by="owner", responsible="office-Same"),
            RoomTaskRow(room="main", task_id="legacy", title="Неоднозначная рабочая карточка", project="Vera",
                        created_by="owner", status="in_progress", lease_holder="claude", holder_session="unregistered-session",
                        lease_until=now + timedelta(hours=1), updated_at=now),
        ])
        await db.commit()
    assert (await read()) == {first: None, second: None}

    async with sqlite_db() as db:
        db.add_all([
            RoomTaskRow(room="main", task_id="one", title="Офис · Проверить доступы серверного диспетчера",
                        project="Office", created_by="owner", status="in_progress", lease_holder="claude",
                        holder_instance=one["instance_id"], holder_epoch=one["epoch"],
                        lease_until=now + timedelta(hours=1)),
            RoomTaskRow(room="main", task_id="two", title="Имя и подробности личного сообщения",
                        project="personal", created_by="owner", status="in_progress", lease_holder="claude",
                        holder_instance=two["instance_id"], holder_epoch=two["epoch"],
                        lease_until=now + timedelta(hours=1)),
        ])
        await db.commit()
    current = await read()
    assert (current[first]["task_id"], current[first]["label"]) == ("one", "Проверить доступы серверного")
    assert (current[second]["task_id"], current[second]["label"]) == ("two", "Личная задача")
    async with sqlite_db() as db:
        await db.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "one")
                         .values(lease_until=now - timedelta(seconds=1)))
        await db.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "two")
                         .values(status="open", lease_holder=None))
        await db.commit()
    assert (await read()) == {first: None, second: None}


async def test_group_key_with_colons_does_not_collide(sqlite_db):
    a = await _session("A", "x@example.invalid")
    b = await _session("B", "x@example.invalid")
    async with sqlite_db() as s:
        for ident, provider, label in ((a["instance_id"], "a:b", "c"), (b["instance_id"], "a", "b:c")):
            await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == ident)
                            .values(account_provider=provider, account_label=label))
        await s.commit()
    groups = (await _get()).json()["accounts"]
    assert len(groups) == 2 and len({g["key"] for g in groups}) == 2


async def test_dispatcher_passport_uses_last_live_receipt(sqlite_db, monkeypatch):
    from dashboard.console import agents_dispatcher
    from vera_shared.db.models_console import ConsoleStudioItemRow

    now = utc_naive_now()
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    async with sqlite_db() as s:
        picked = InboxItemRow(source_kind="event", source_ref="D1-a", status="decided",
                              received_at=now - timedelta(seconds=52), decided_at=now - timedelta(seconds=2),
                              kv_receipt={"dispatcher_model_served": "model-that-replied"})
        unrelated = InboxItemRow(source_kind="event", source_ref="other", status="decided",
                                 kv_receipt={"dispatcher_model_served": "unrelated-model-that-replied"})
        s.add_all([picked, unrelated])
        await s.flush()
        item_id = picked.id
        s.add_all([
            InboxAttemptRow(item_id=item_id, n=1, queue="agent.office", provider="openai",
                            model="codex-real", outcome="ok", at=now - timedelta(seconds=2)),
            InboxAttemptRow(item_id=unrelated.id, n=1, queue="other", provider="openai",
                            model="unrelated-model", outcome="ok", at=now),
            ConsoleStudioItemRow(kind="inbox", id="config", body={"enabled": True,
                                                                  "checked": now.isoformat()}),
        ])

    live = {"active": True, "mode": "live", "host": "test-server / dispatcher", "target_s": 60,
            "queue": "agent.office", "checked_at": now.isoformat(), "last_result_at": now.isoformat(),
            "room_status": "ready", "last_item_id": item_id}

    async def state(_):
        return live

    monkeypatch.setattr(agents_dispatcher.live_dispatcher, "read_state", state)
    card = (await _get()).json()["dispatcher"]
    assert (card["name"], card["mode"], card["alive"]) == ("Server_Dispatcher", "live", True)
    assert card["host"] == "test-server / dispatcher" and card["room_status"] == "ready"
    assert card["queue_name"] == "agent.office" and card["model"] == "codex-real"
    assert card["model_served"] == "model-that-replied"
    assert card["target_s"] == 30 and card["within"] == 0

    async with sqlite_db() as s:   # тихое перечитывание: попытка новее, квитанция прежняя
        s.add(InboxAttemptRow(item_id=item_id, n=2, queue="agent.office", provider="openai",
                              model="codex-newer", outcome="ok", at=now + timedelta(minutes=3)))
    card = (await _get()).json()["dispatcher"]
    assert card["model"] == "codex-newer" and card["model_served"] is None

    live.update(active=False, checked_at=(now - timedelta(minutes=5)).isoformat())
    card = (await _get()).json()["dispatcher"]
    assert (card["name"], card["mode"], card["alive"]) == ("Acer_Dispatcher", "legacy", True)
    assert card["runtime_error"] == "dispatcher_pulse_lost"
    assert card["room_status"] is None and card["model"] is None
    assert card["model_served"] is None

    async with sqlite_db() as s:
        cfg = await s.get(ConsoleStudioItemRow, ("inbox", "config"))
        cfg.body = {"enabled": False}
    card = (await _get()).json()["dispatcher"]
    assert card["mode"] == "live" and card["alive"] is False and card["room_status"] is None


async def test_shadow_passport_does_not_claim_delivery_or_online(sqlite_db, monkeypatch):
    from dashboard.console import agents_dispatcher

    now = utc_naive_now()
    monkeypatch.setenv("DISPATCHER_MODE", "shadow")

    async def shadow_at(_):
        return now

    monkeypatch.setattr(agents_dispatcher, "_shadow_at", shadow_at)
    card = (await _get()).json()["dispatcher"]
    assert card["mode"] == "shadow" and card["shadow_at"] is not None
    assert card["alive"] is None and card["room_status"] is None and card["model"] is None


async def test_dispatcher_passport_reads_real_d1_pulse(sqlite_db, monkeypatch):
    pytest.importorskip("vera_shared.inbox.live_dispatcher")
    from vera_shared.db.models_console import ConsoleStudioItemRow

    monkeypatch.setenv("DISPATCHER_MODE", "live")
    now = utc_naive_now()
    async with sqlite_db() as s:
        s.add(ConsoleStudioItemRow(kind="dispatcher_runtime", id="live", body={
            "mode": "live", "status": "ok", "host": "d1 test", "queue": "agent.office",
            "checked_at": now.isoformat(), "target_s": 60, "room_status": "ready",
        }))
    found = (await _get()).json()["dispatcher"]
    assert found["alive"] is True and found["host"] == "d1 test" and found["room_status"] == "ready"
    assert found["owner_control_available"] is False
    async with client(console_app()) as api:
        assert (await api.put(URL + "/dispatcher-mode", json={"mode": "paused"})).status_code == 409
    async with sqlite_db() as s:
        row = await s.get(ConsoleStudioItemRow, ("dispatcher_runtime", "live"))
        row.body = {**row.body, "checked_at": (now - timedelta(minutes=2)).isoformat()}
    expired = (await _get()).json()["dispatcher"]
    assert expired["alive"] is False and expired["room_status"] is None


async def test_owner_pause_only_switches_d1_and_requires_a_fresh_pulse_on_resume(sqlite_db, monkeypatch):
    from dashboard.console.studio_team import state as studio
    from vera_shared.inbox import live_dispatcher

    url = URL + "/dispatcher-mode"
    monkeypatch.setenv("DISPATCHER_MODE", "live")
    monkeypatch.setenv("INBOX_LEGACY_TICK", "on")
    now = utc_naive_now()
    config = await studio.put("inbox", "config", {
        "enabled": True, "fast_dispatch": True, "checked": now.isoformat(),
    })
    runtime = await studio.put(live_dispatcher.KIND, live_dispatcher.KEY, {
        "mode": "live", "status": "ok", "checked_at": now.isoformat(), "last_item_id": 7,
        "control_version": live_dispatcher.CONTROL_VERSION,
    })
    assert await live_dispatcher.active()

    async with client(console_app(), signed_in=False) as api:
        assert (await api.put(url, json={"mode": "paused"})).status_code == 401
    async with client(console_app()) as api:
        cross_origin = await api.put(url, json={"mode": "paused"}, headers={"origin": "https://other.invalid"})
        assert cross_origin.status_code == 403
        assert (await api.put(url, json={"mode": "off"})).status_code == 422
        assert (await api.put(url, json={"mode": "paused"})).json() == {"ok": True}
        paused = (await api.get(URL)).json()["dispatcher"]
        assert paused["requested_mode"] == "paused" and paused["mode"] == "legacy"
        assert paused["owner_control_available"] is True
        assert not await live_dispatcher.active()
        assert await studio.find("inbox", "config") == config
        assert await studio.find(live_dispatcher.KIND, live_dispatcher.KEY) == runtime
        control = await live_dispatcher.read_control()
        assert (await api.put(url, json={"mode": "paused"})).json() == {"ok": True}
        assert await live_dispatcher.read_control() == control
        unsupported = {key: value for key, value in runtime.items() if key != "control_version"}
        await studio.put(live_dispatcher.KIND, live_dispatcher.KEY, unsupported)
        old_worker = (await api.get(URL)).json()["dispatcher"]
        assert old_worker["requested_mode"] == "paused" and old_worker["mode"] == "live"
        assert old_worker["owner_control_available"] is False
        await studio.put(live_dispatcher.KIND, live_dispatcher.KEY, runtime)
        assert (await api.put(url, json={"mode": "live"})).json() == {"ok": True}
        assert not await live_dispatcher.active()
        await studio.put(live_dispatcher.KIND, live_dispatcher.KEY,
                         {**runtime, "checked_at": utc_naive_now().isoformat()})
        assert await live_dispatcher.active()
        assert not live_dispatcher.owner_control_available({**runtime, "error": "stopped"}, utc_naive_now())

        monkeypatch.setenv("DISPATCHER_MODE", "off")
        assert (await api.put(url, json={"mode": "paused"})).status_code == 409
        assert (await api.get(URL)).json()["dispatcher"]["owner_control_available"] is False
