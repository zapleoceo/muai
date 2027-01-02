"""Real PM role and queue, isolated SQLite and a fake Broker."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard import pm_supervision
from dashboard.console import office_pm, pm_brief_role, pm_first_pass, studio_tasks
from dashboard.console.department import role_worker, store, worker
from dashboard.console.inbox import delivery_recovery
from dashboard.console.studio_team import state as st
from office_pm_helpers import pm_test_route
from sqlalchemy import select
from test_inbox_recovery import configure
from test_pm_engine import BRIEF, drive
from test_pm_engine import broker as broker_fixture
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.inbox import jobs
from vera_shared.inbox.delivery import selection
from vera_shared.office import pm_owner_choice
from vera_shared.office.janitor import github as release_github
from vera_shared.office.janitor.prs import PrRef, PrStatus
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.owner_task_actions import snooze_by_owner
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
broker = broker_fixture


def card(key: str, **fields) -> Task:
    return Task(**{"room": "main", "task_id": key, "title": "Исправить панель отчёта", "project": "muai",
                   "status": "open", "auto_pickup": True, "created_by": "codex",
                   "next_action": "Добавить поле", **fields})


@pytest.mark.parametrize("creator", ["owner", "dot", "codex"])
async def test_concurrent_intake_research_and_issue(broker, monkeypatch, creator):
    monkeypatch.setenv("OFFICE_BROKER_GITHUB_REPOS", "muai=zapleoceo/muai")
    monkeypatch.setenv("OFFICE_JANITOR_REPOS", "zapleoceo/muai,zapleoceo/sim")
    monkeypatch.setattr(release_github, "_cache", release_github.PrStatusCache())
    release_github.get_cache().put(PrRef("zapleoceo/muai", 99), PrStatus(True, True), time.monotonic())
    broker.replies = [BRIEF]
    async with get_session() as db:
        db.add_all([card("a", created_by=creator, depends_on=["secret-old", "hidden"], paths=["private/test.py"], refs=[
            {"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/99", "excerpt": "private excerpt"},
            {"kind": "url", "ref": "https://github.com/zapleoceo/muai/pull/100"},
            {"kind": "url", "ref": "https://github.com/zapleoceo/sim/pull/101"},
            {"kind": "url", "ref": "https://example.test/github.com/zapleoceo/muai/pull/102"}]),
                    card("secret-old", status="done"), card("hidden", personal=True, status="done"),
                    card("other", project="other", status="done")])
    now = utc_naive_now()
    results = await asyncio.gather(pm_first_pass.start(now), pm_first_pass.start(now))
    assert sorted(results) == [[], ["a"]]
    await asyncio.gather(pm_brief_role.intake(), pm_brief_role.intake())
    assert len(await store.rows()) == 1
    assert (await drive())["state"] == "done"
    assert len(broker.bodies) == 1
    payload = broker.bodies[0]["messages"][1]["content"]
    assert "secret-old" not in payload and "hidden" not in payload and "private/" not in payload
    assert "github.com" not in payload and "private excerpt" not in payload
    assert json.loads(payload)["related"] == [
        {"dependencies": {"done": 1}, "unknown": 1, "files": 1, "repository_configured": True,
         "linked_pull_requests": {"deployment_recorded": 1, "unknown": 1}},
        {"similar_titles": {"done": 1}}]
    assert "Связанный PR может быть аналогом" in broker.bodies[0]["messages"][0]["content"]
    async with get_session() as db:
        item = await db.get(Task, ("main", "a"))
        assert item.created_by == creator and item.auto_pickup and "Проверить пульт" in item.next_action
        policy = await pm_owner_choice.policy_for(db, item)
        assert policy["access_required"] and not policy["trusted"] and policy["qa_required"]
        assert not policy["estimate_pending"]
        assert not await pm_owner_choice.room_provenance(db, item, dict(policy, room_event_id=99999))
        assert len(list(await db.scalars(select(Event).where(
            Event.data["action"].as_string() == "pm_room_preparation")))) == 1
    assert not await pm_first_pass.start(now)


async def test_room_card_admitted_by_supervisor_on_first_pass(broker):
    async with get_session() as db:
        db.add(card("first"))
    now = utc_naive_now()
    await pm_supervision.reconcile_office(now)
    row = await st.require(office_pm.KIND, "first")
    assert row["state"] == "queued" and row["estimate_pending"] and row["room_event_id"]
    await pm_supervision.reconcile_office(now)
    assert (await st.require(office_pm.KIND, "first"))["room_event_id"] == row["room_event_id"]
    assert not broker.bodies


@pytest.mark.parametrize("hold", ["executor_wait", "owner_snooze"])
async def test_parked_room_preparation_is_hidden_and_does_not_run(broker, monkeypatch, hold):
    now = utc_naive_now()
    async with get_session() as db:
        db.add(card("parked"))
    assert await pm_first_pass.start(now) == ["parked"]
    await pm_brief_role.intake()
    draft = await st.require(office_pm.KIND, "parked")
    if hold == "owner_snooze":
        _, basis = await pm_brief_role._basis(draft["project"])
        draft = await st.put(office_pm.KIND, "parked", {
            **draft, **basis, "estimate_draft": "Сохранённое ТЗ", "models": ["sonnet"],
        })
    event = await store.require(draft["engine"])
    assert [row["task_id"] for row in (await studio_tasks.preparations())["items"]] == ["parked"]

    if hold == "owner_snooze":
        await snooze_by_owner(room="main", task_id="parked", reason="До ответа владельца", span=timedelta(hours=2))
    else:
        async with get_session() as db:
            task = await db.get(Task, ("main", "parked"))
            task.status = "in_progress"
            task.fencing_token = 1
            task.waiting_until = now + timedelta(hours=2)
            task.waiting_reason = "До ответа оператора"

    assert not (await studio_tasks.preparations())["items"]
    await role_worker.step(event)
    assert (await store.require(event["id"]))["state"] == "done"
    assert not broker.bodies
    await pm_brief_role.intake()
    saved = await st.require(office_pm.KIND, "parked")
    if hold == "owner_snooze":
        assert saved == draft
        monkeypatch.setattr(pm_first_pass, "utc_naive_now", lambda: now + timedelta(hours=3))
        assert [row["task_id"] for row in (await studio_tasks.preparations())["items"]] == ["parked"]
        await pm_brief_role.intake()
        returned = await st.require(office_pm.KIND, "parked")
        assert returned["engine"] is None and returned["attempts"] == draft["attempts"] + 1
        await pm_brief_role.intake()
        resumed = await st.require(office_pm.KIND, "parked")
        assert resumed["engine"] and resumed["engine"] != event["id"]
        await role_worker.step(await store.require(resumed["engine"]))
        assert len(broker.bodies) == 1
        assert json.loads(broker.bodies[0]["messages"][1]["content"])["brief"] == "Сохранённое ТЗ"
    else:
        assert saved["state"] == "ready" and not saved["estimate_pending"]


async def test_first_pass_keeps_talk_recordings_in_their_existing_workflow(broker):
    now = utc_naive_now()
    async with get_session() as db:
        recording = EventRow(source="voice", source_event_id="example-recording", occurred_at=now)
        command = EventRow(source="voice_command", source_event_id="example-command", occurred_at=now)
        db.add_all([recording, command])
        await db.flush()
        recording_key, command_key = f"vera-inbox-{recording.id}", f"vera-inbox-{command.id}"
        raw = card(recording_key, created_by="office_dashboard", responsible=selection.SERVER_DISPATCHER,
                   refs=[{"kind": "event", "ref": str(recording.id)}])
        directed = card(command_key, created_by="office_dashboard", responsible=selection.SERVER_DISPATCHER,
                        refs=[{"kind": "event", "ref": str(command.id)}])
        db.add_all([raw, directed, card("room-order")])
    async with get_session() as db:
        assert not await pm_first_pass.pending_admission(db, raw, now)
    assert set(await pm_first_pass.start(now)) == {command_key, "room-order"}
    assert await st.find(office_pm.KIND, recording_key) is None
    async with get_session() as db:
        saved = await db.get(Task, ("main", recording_key))
        assert saved.auto_pickup and saved.responsible == selection.SERVER_DISPATCHER


async def test_skipped_lock_preserves_next_admission_attempt(broker, monkeypatch):
    async with get_session() as db:
        db.add(card("skipped", project="aibroker"))
    now = utc_naive_now() + timedelta(hours=1)
    with monkeypatch.context() as patch:
        patch.setattr(pm_first_pass, "_start", AsyncMock(return_value=False))
        assert "skipped" not in await pm_supervision.reconcile_office(now)
    assert await pm_first_pass.start(now + timedelta(minutes=1)) == ["skipped"]


async def test_broken_classification_does_not_block_a_second_card(broker, monkeypatch):
    async def classify(project, title, goal):
        if title == "bad":
            raise ValueError("private context")
        return True

    async with get_session() as db:
        db.add_all([card("bad", title="bad"), card("good")])
    now = utc_naive_now() + timedelta(hours=1)
    with monkeypatch.context() as patch:
        patch.setattr(pm_first_pass.pm_intake, "required", classify)
        assert "bad" not in await pm_supervision.reconcile_office(now)
    assert (await st.require(office_pm.KIND, "good"))["estimate_pending"]
    async with get_session() as db:
        assert not (await db.get(Task, ("main", "bad"))).next_checkpoint_at


async def test_slow_brief_does_not_trigger_a_false_assignment(broker):
    async with get_session() as db:
        db.add(card("slow", project="aibroker"))
    now = utc_naive_now()
    assert await pm_first_pass.start(now) == ["slow"]
    assert "slow" not in await pm_supervision.reconcile_office(now + timedelta(hours=1))
    async with get_session() as db:
        item = await db.get(Task, ("main", "slow"))
        assert not item.next_checkpoint_at
        assert await pm_first_pass.available(db, item, now, pending=True)


async def test_all_eligible_without_overwriting_holds(broker, monkeypatch):
    protected = [{"personal": True}, {"auto_pickup": False}, {"responsible": "Engineer"},
                 {"status": "blocked"}, {"lease_holder": "taken"},
                 {"project": "itstep"}, {"created_by": "intake"}, {"priority": 3}, {"fencing_token": 1},
                 {"waiting_reason": "wait"}, {"pending_handoff_to": "other"}, {"estimate_hours": 2}]
    async with get_session() as db:
        db.add_all([card(f"safe-{i}", **override) for i, override in enumerate(protected)])
        db.add_all([card(f"work-{i}") for i in range(7)] + [card("failed")])
    await st.put(office_pm.KIND, "failed", {"state": "failed"})
    monkeypatch.setenv("PM_ENGINE", "drain")
    assert not await pm_first_pass.start(utc_naive_now())
    monkeypatch.setenv("PM_ENGINE", "on")
    assert set(await pm_first_pass.start(utc_naive_now())) == {f"work-{i}" for i in range(7)}
    assert not await pm_first_pass.start(utc_naive_now())
    assert not broker.bodies




@pytest.mark.parametrize(("ticket", "has_estimate"), [
    (None, True), ("waiting_executor", True), ("queued", True), ("self", True), ("self", False),
])
async def test_wait_for_dependencies_then_dispatch_once(broker, monkeypatch, ticket, has_estimate):
    async def routes(db, *args, **kwargs):
        return {"Panel": await pm_test_route(db, "Panel")}

    monkeypatch.setattr(selection, "pm_routes", routes)
    broker.replies = [BRIEF] if has_estimate else [json.dumps({**json.loads(BRIEF), "work_estimate": None}), BRIEF]
    await configure()
    project = "muai" if ticket == "self" else "aibroker"
    async with get_session() as db:
        db.add_all([card("a", project=project, depends_on=["dep"]), card("dep", status="blocked"),
                    Event(id=71, room="main", task_id="a", kind="created", agent="codex")])
        if ticket and ticket != "self":
            db.add(Item(kind=jobs.DELIVERY, id="71", body={
                "id": "71", "task": "a", "room": "main", "state": ticket, "at": jobs.stamp(utc_naive_now())}))
    assert await pm_first_pass.start(utc_naive_now()) == ["a"]
    await drive()
    if not has_estimate:  # the estimate is asked for separately, before the dependency is done
        await st.put(office_pm.KIND, "a", {**await st.require(office_pm.KIND, "a"), "until": ""})
    for _ in range(4):
        await worker.tick(schedule=False)
    live = await st.require(office_pm.KIND, "a")
    assert live["state"] == "retry" and live["brief"] and live["estimate_pending"]
    assert live["work_estimate"]
    assert not await delivery_recovery.recheck_delivery("main", "a", dispatch=True)
    async with get_session() as db:
        task = await db.get(Task, ("main", "a"))
        assert not task.auto_pickup and task.responsible == "PM"
        assert await check_new_lease(db, task, utc_naive_now(), agent="dot", via="claim") is None
        assert not await db.scalar(select(Message.id))
        (await db.get(Task, ("main", "dep"))).status = "done"
    for _ in range(3):
        await worker.tick(schedule=False)
    assert (await st.require(office_pm.KIND, "a"))["state"] == "ready"
    assert len(broker.bodies) == (1 if has_estimate else 2)
    for _ in range(2):
        await pm_supervision.reconcile_office(utc_naive_now())
    async with get_session() as db:
        task = await db.get(Task, ("main", "a"))
        notices = list(await db.scalars(select(Message)))
        if ticket == "self":
            assert task.auto_pickup and not notices
            return
        assert task.responsible == "Panel"
        assert [(m.status, m.to_agent) for m in notices] == [("request", "dot")]
        item, = await db.scalars(select(Item).where(Item.kind == jobs.DELIVERY))
        assert item.id == "71" and item.body["state"] == "sent"
        assert (await selection.reserved_slots(db, "main", utc_naive_now()))["panel"] == 1


async def test_failure_retains_room_card_and_names_it_in_notice(broker):
    broker.replies = ["{}"]
    async with get_session() as db:
        db.add(card("a"))
    assert await pm_first_pass.start(utc_naive_now()) == ["a"]
    original = await st.require(office_pm.KIND, "a")
    assert (await drive())["state"] == "failed"
    stopped = await st.require(office_pm.KIND, "a")
    assert stopped["help_card"] is None and stopped["room_event_id"] == original["room_event_id"]
    await st.put(office_pm.KIND, "a", {k: v for k, v in stopped.items() if k != "help_card"})
    await office_pm.escalate_failed()
    async with get_session() as db:
        task, = await db.scalars(select(Task))
        assert task.responsible == "PM" and not task.auto_pickup
        assert task.next_action == original["goal"]
        notices = list(await db.scalars(select(Message)))
        assert sorted(m.to_agent for m in notices) == ["claude-duet", "dot"]
        assert all(m.task_id == "a" and m.message_id == f"pm-brief-failed-a-{m.to_agent}" for m in notices)
        assert all("Карточка a сохранена" in m.body and "карточки в Room нет" not in m.body for m in notices)


async def _correct(key, **fields):
    from vera_shared.room.task_metadata import correct_metadata

    async with get_session() as db:
        updated = (await db.get(Task, ("main", key))).updated_at.isoformat()
    await correct_metadata(room="main", task_id=key, agent="dot", expected_updated_at=updated,
                           reason="Уточнение поручения", **fields)


async def test_stale_room_failure_restarts_preparation_for_the_corrected_goal(broker):
    async with get_session() as db:
        db.add(card("corrected"))
    assert await pm_first_pass.start(utc_naive_now()) == ["corrected"]
    await pm_brief_role.intake()
    old = await st.require(office_pm.KIND, "corrected")
    assert old["engine"]
    goal = "Добавить выгрузку"
    await _correct("corrected", next_action=goal)
    async with st.atomic():
        await office_pm.give_up("corrected", "Исходная подготовка завершилась ошибкой")
    fresh = await st.require(office_pm.KIND, "corrected")
    assert fresh["state"] == "queued" and fresh["goal"] == goal
    assert fresh["room_event_id"] == old["room_event_id"] and fresh["attempts"] == old["attempts"] + 1
    assert not fresh.get("engine") and "help_card" not in fresh
    async with get_session() as db:
        assert not list(await db.scalars(select(Message)))


@pytest.mark.parametrize("phase", ["before", "running", "finish"])
async def test_correction_replaces_only_the_stale_room_brief(broker, monkeypatch, phase):
    from dashboard.console.department import role_worker

    revised = json.dumps({**json.loads(BRIEF), **dict.fromkeys(json.loads(BRIEF).keys() - {
        "complexity", "model", "qa_required", "decision_reason", "work_estimate"}, "Проверить выгрузку")})
    broker.replies = [revised] if phase == "before" else [BRIEF, revised]
    async with get_session() as db:
        db.add(card("corrected"))
    assert await pm_first_pass.start(utc_naive_now()) == ["corrected"]
    if phase != "before":
        await worker.tick(schedule=False)
        assert len(broker.keys) == 1
    original = await st.require(office_pm.KIND, "corrected")
    goal = "Добавить выгрузку"
    if phase == "finish":
        finish = role_worker._finish

        async def correct_before_effect(row, end):
            await _correct("corrected", next_action=goal)
            await finish(row, end)

        with monkeypatch.context() as patch:
            patch.setattr(role_worker, "_finish", correct_before_effect)
            await worker.tick(schedule=False)
    else:
        await _correct("corrected", next_action=goal)
        await pm_brief_role.intake()
    fresh = await st.require(office_pm.KIND, "corrected")
    assert fresh["goal"] == goal and fresh["room_event_id"] == original["room_event_id"]
    assert fresh["attempts"] == original["attempts"] + 1
    assert not any(fresh.get(k) for k in ("brief", "engine", "broker_key", "work_estimate"))
    for _ in range(4):
        await worker.tick(schedule=False)
    ready = await st.require(office_pm.KIND, "corrected")
    assert ready["state"] == "ready" and ready["engine"] != original.get("engine")
    assert len(broker.keys) == len(broker.bodies) == (1 if phase == "before" else 2)
    assert goal in str(json.loads(broker.bodies[-1]["messages"][1]["content"]))
    async with get_session() as db:
        task = await db.get(Task, ("main", "corrected"))
        assert "Проверить выгрузку" in task.next_action and "Проверить пульт" not in task.next_action
        assert len(list(await db.scalars(select(Event).where(Event.kind == "qa_required")))) == 1


@pytest.mark.parametrize("prepared", [False, True])
async def test_correction_respects_manual_assignment(broker, monkeypatch, prepared):
    from vera_shared.office import pm_executor_profiles, pm_lease_refusal

    broker.replies = [BRIEF, BRIEF]
    async with get_session() as db:
        db.add(card("manual", depends_on=["ci"] if prepared else []))
        if prepared:
            db.add(card("ci", status="blocked"))
    assert await pm_first_pass.start(utc_naive_now()) == ["manual"]
    if prepared:
        await drive()
        assert (await st.require(office_pm.KIND, "manual"))["state"] == "retry"
        async with get_session() as db:
            (await db.get(Task, ("main", "ci"))).status = "done"
    await _correct("manual", next_action="Проверить выгрузку", responsible="Panel")
    await worker.tick(schedule=False)
    assert len(broker.bodies) == int(prepared)
    async with get_session() as db:
        task = await db.get(Task, ("main", "manual"))
        assert task.responsible == "Panel" and task.next_action == "Проверить выгрузку"

    pending = await st.require(office_pm.KIND, "manual")
    assert pending["estimate_pending"] and pending["responsible"] == "Panel"
    assert not pending.get("work_estimate") and not pending.get("brief")
    for _ in range(4):
        await worker.tick(schedule=False)
    async with get_session() as db:
        task = await db.get(Task, ("main", "manual"))
        assert task.responsible == "Panel" and not task.auto_pickup and not task.waiting_reason
        assert task.next_action == "Проверить выгрузку"
        policy = await pm_owner_choice.policy_for(db, task)
        assert policy["manual"] == "Panel" and not policy["estimate_pending"]
        assert policy["work_estimate"] == json.loads(BRIEF)["work_estimate"]
        monkeypatch.setattr(pm_executor_profiles, "profiles", AsyncMock(return_value={
            "one": ("codex", "Panel", {}), "two": ("codex", "Other", {}),
            "server": ("broker-test", "Panel", {})}))
        now = utc_naive_now()
        assert await pm_lease_refusal.refusal(db, task, now, "codex", "Other", None, explicit=True)
        assert await pm_lease_refusal.refusal(db, task, now, "broker-test", "Panel", None, explicit=True)
        assert not await pm_lease_refusal.refusal(db, task, now, "codex", "Panel", None, explicit=True)


async def test_locked_room_card_does_not_block_other_briefs(broker, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    broker.replies = [BRIEF]
    async with get_session() as db:
        db.add_all([card("a"), card("b")])
    assert set(await pm_first_pass.start(utc_naive_now())) == {"a", "b"}
    get = AsyncSession.get
    seen = []

    async def skip_first(db, model, ident, **kw):
        if model is Task and ident == ("main", "a") and kw.get("with_for_update"):
            seen.append(kw["with_for_update"])
            return None
        return await get(db, model, ident, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "get", skip_first)
        await pm_brief_role.intake()
    assert seen == [{"skip_locked": True}]
    assert not (await st.require(office_pm.KIND, "a")).get("engine")
    assert (await st.require(office_pm.KIND, "b"))["engine"]
    for _ in range(4):
        await worker.tick(schedule=False)
    assert len(broker.keys) == 2
    for key in ("a", "b"):
        assert (await st.require(office_pm.KIND, key))["state"] == "ready"
