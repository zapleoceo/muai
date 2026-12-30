"""Трекер задач, шаг 2b: attention в списках, очередь, ожидание, room_task_next."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from question_kit import for_the_owner
from room_kit import ROUTING
from vera_mcp import room_tools as r
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskQuestionRow, RoomTaskRow
from vera_shared.room import tasks
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.tasks import StaleLease
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


def ctx(client: str):
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": client})))


CLAUDE, CODEX = ctx("claude"), ctx("codex")

LONG_AGO = datetime(2020, 1, 1)
OWNER = ctx("owner")


async def set_row(task_id: str, **fields) -> None:
    async with get_session() as s:
        row = await s.get(RoomTaskRow, ("main", task_id))
        for k, v in fields.items():
            setattr(row, k, v)


async def by_id(**kw) -> dict:
    return {t["task_id"]: t for t in (await r.room_tasks(**kw))["tasks"]}


async def test_rebind_and_renewal_do_not_restart_claim_progress_window(sqlite_db):
    await r.room_task_claim("fresh", CLAUDE)
    now = utc_naive_now()
    key = ("main", "fresh")
    async with get_session() as db:
        row = await db.get(RoomTaskRow, key)
        row.last_progress_at = now - timedelta(days=6)
        row.lease_until = now + timedelta(hours=5)
        assert (await attention_map(db, [row], now + timedelta(seconds=28)))[key].state == "in_progress"
        for kind, mode in (("heartbeat", "heartbeat"), ("rebind", "rebind"), ("rebind", "renewed")):
            await record_event(db, room="main", task_id="fresh", kind=kind, agent="claude",
                               data={"mode": mode}, at=now + timedelta(hours=2))
        await db.flush()
        label = (await attention_map(db, [row], now + timedelta(hours=3)))[key]
        assert label.state == "stale_progress" and label.label_ru == "нет обновления 3 ч"
        accepted = now + timedelta(hours=3)
        row.lease_holder = "codex"
        row.fencing_token += 1
        await record_event(db, room="main", task_id="fresh", kind="handoff_accept", agent="codex",
                           fencing_token=row.fencing_token, at=accepted)
        await db.flush()
        label = (await attention_map(db, [row], accepted + timedelta(seconds=28)))[key]
        assert (label.state, label.since) == ("in_progress", accepted)


async def test_room_tasks_carries_attention_and_queue_filters(sqlite_db):
    await r.room_task_open("free", CODEX, **ROUTING)
    await r.room_task_claim("held", CLAUDE)
    await r.room_task_claim("gone", CLAUDE)
    await set_row("gone", lease_until=LONG_AGO)
    await r.room_task_claim("fin", CLAUDE)
    await r.room_task_release("fin", 1, CLAUDE)
    states = {k: v["attention"]["state"] for k, v in (await by_id()).items()}
    assert states == {"free": "unassigned", "held": "in_progress", "gone": "lease_expired",
                      "fin": "done"}
    assert set(await by_id(queue="open")) == {"free", "held", "gone"}
    assert set(await by_id(queue="unclaimed")) == {"free", "gone"}


async def test_mcp_snooze_masks_expiry_only_in_presentation(sqlite_db):
    from vera_shared.room.owner_task_actions import snooze_by_owner
    from vera_shared.room.task_attention import attention_map
    from vera_shared.room.task_events import record_event
    from vera_shared.timeutil import utc_naive_now

    await r.room_task_claim("T", CLAUDE)
    await set_row("T", lease_until=LONG_AGO)
    result = await snooze_by_owner(room="main", task_id="T", reason="позже", span=timedelta(hours=1))
    until = datetime.fromisoformat(result["snoozed_until"])
    async with get_session() as db:
        await record_event(db, room="main", task_id="T", kind="watchdog_action", data={"action": "notice"})
    async with get_session() as db:
        task = await db.get(RoomTaskRow, ("main", "T"))
        raw = (await attention_map(db, [task], utc_naive_now()))["main", "T"]
        assert raw.state == "lease_expired" and raw.since == LONG_AGO
    view = (await by_id(status="in_progress"))["T"]["attention"]
    assert view["state"] == "paused" and view["owner_signal"] == "deferred"
    assert view["label"] == f"◷ Отложено владельцем до {until:%d.%m.%Y %H:%M} UTC"
    assert view["owner_paused"] and view["snoozed_until"] == result["snoozed_until"]
    assert view["since"] is None
    assert (await r.room_inbox(CLAUDE))["my_tasks"][0]["attention"] == view
    await snooze_by_owner(room="main", task_id="T", reason="срок вышел", span=timedelta(seconds=-1))
    expired = (await by_id())["T"]["attention"]
    assert expired["state"] == "lease_expired" and expired["owner_signal"] is None
    assert not expired["owner_paused"] and expired["snoozed_until"] is None


async def test_mcp_indefinite_owner_pause_preserves_open_question(sqlite_db):
    from vera_shared.room.owner_actions import pause_by_owner

    await r.room_task_claim("T", CLAUDE)
    await pause_by_owner(room="main", task_id="T", reason="позже")
    paused = (await by_id())["T"]["attention"]
    assert paused["label"] == "◷ Отложено владельцем"
    assert paused["owner_paused"] and paused["snoozed_until"] is None
    async with get_session() as db:
        db.add(RoomTaskQuestionRow(room="main", task_id="T", asked_by="claude", question="?"))
    await for_the_owner()
    asked = (await by_id())["T"]["attention"]
    assert asked["owner_paused"] and asked["owner_signal"] == "question"
    assert asked["state"] == "needs_owner" and asked["since"]


async def test_open_question_marks_needs_owner_and_pause_comes_from_events(sqlite_db):
    await r.room_task_claim("T", CLAUDE)
    async with get_session() as s:
        s.add(RoomTaskQuestionRow(room="main", task_id="T", asked_by="claude", question="?"))
    await for_the_owner()
    assert (await by_id())["T"]["attention"]["state"] == "needs_owner"
    async with get_session() as s:
        (await s.get(RoomTaskQuestionRow, 1)).status = "answered"
    await r.room_task_state("T", 1, CLAUDE, "paused", "later")
    assert (await by_id())["T"]["attention"]["state"] == "paused"
    async with get_session() as s:
        (await s.get(RoomTaskQuestionRow, 1)).status = "acked"  # S4: до ack resume запрещён
    await r.room_task_state("T", 1, CLAUDE, "resumed", "go")
    assert (await by_id())["T"]["attention"]["state"] == "in_progress"


async def test_wait_sets_deadline_event_and_progress_clears_it(sqlite_db):
    await r.room_task_claim("T", CLAUDE)
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError, match="room_task_ask"):
        await r.room_task_wait("T", 1, CLAUDE, 3600, "CI is running", decision_owner="owner")
    task_ = (await r.room_task_wait("T", 1, CLAUDE, 3600, "CI is running"))["task"]
    assert task_["waiting_reason"] == "CI is running" and task_["waiting_until"]
    assert (await by_id())["T"]["attention"]["state"] == "waiting"
    assert [e["kind"] for e in (await r.room_task_history("T"))["events"]][-1] == "waiting"
    await set_row("T", waiting_until=LONG_AGO)
    assert (await by_id())["T"]["attention"]["state"] == "stale_progress"
    cleared = (await r.room_task_progress("T", 1, CLAUDE, "CI green"))["task"]
    assert cleared["waiting_until"] is None


async def test_wait_requires_live_lease(sqlite_db):
    await r.room_task_claim("T", CLAUDE)
    with pytest.raises(StaleLease):
        await r.room_task_wait("T", 1, CODEX, 600, "x")


async def test_inbox_lists_my_tasks_with_attention(sqlite_db):
    await r.room_task_claim("mine", CLAUDE)
    await r.room_task_claim("theirs", CODEX)
    mine = (await r.room_inbox(CLAUDE))["my_tasks"]
    assert [(t["task_id"], t["attention"]["state"]) for t in mine] == [("mine", "in_progress")]


async def test_update_validates_and_stores_queue_fields(sqlite_db):
    await r.room_task_claim("T", CLAUDE)
    task_ = (await r.room_task_update("T", 1, CLAUDE, project="vera3", depends_on=["A"],
                                      auto_pickup=True))["task"]
    assert (task_["project"], task_["depends_on"], task_["auto_pickup"]) == (
        "vera3", ["A"], True)
    for bad in ({"depends_on": ["T"]}, {"depends_on": ["A", "A"]}, {"project": "bad name"}):
        with pytest.raises(ValueError, match="depend|project"):
            await tasks.update(room="main", task_id="T", agent="claude", fencing_token=1,
                               **bad)


async def test_open_accepts_queue_fields_so_task_is_pickable_at_creation(sqlite_db):
    refs = [{"kind": "jira", "ref": "SIN-1", "excerpt": "x"}]
    opened = (await r.room_task_open("Q", OWNER, project="vera3", priority=0, auto_pickup=True, responsible="editor",
                                     depends_on=["A"], next_action="start", refs=refs))
    task_ = opened["task"]
    assert (task_["project"], task_["priority"], task_["auto_pickup"], task_["depends_on"],
            task_["next_action"], task_["refs"]) == ("vera3", 0, True, ["A"], "start", refs)
    assert (await r.room_task_next(CLAUDE))["task"] is None  # зависимость A не done
    again = (await r.room_task_open("Q", CODEX, priority=3))["task"]
    assert again["priority"] == 0  # существующую задачу открытие не правит
    await r.room_task_open("A", OWNER, **ROUTING)
    await r.room_task_claim("A", OWNER)
    await r.room_task_release("A", 1, OWNER)
    assert (await r.room_task_next(CLAUDE, project="vera3"))["task"]["task_id"] == "Q"


@pytest.mark.parametrize("bad", [
    {"depends_on": ["Q"]}, {"project": "bad name"}, {"priority": 4},
    {"next_action": "x" * 2001}, {"refs": [{"kind": "nope", "ref": "x"}]}])
async def test_open_validates_queue_fields(sqlite_db, bad):
    with pytest.raises(ValueError, match="depend|project|priority|next_action|ref"):
        await tasks.open_task(room="main", task_id="Q", agent="owner", title=None, paths=None,
                              **bad)
    assert (await r.room_tasks())["tasks"] == []


# ─── room_task_next ──────────────────────────────────────────────────────────


async def token(task_id: str) -> int:
    return (await by_id())[task_id]["fencing_token"]


async def queued(task_id: str, *, auto_pickup: bool = True, **fields) -> None:
    await r.room_task_claim(task_id, OWNER)
    await r.room_task_update(task_id, await token(task_id), OWNER, auto_pickup=auto_pickup,
                             **fields)
    await r.room_task_release(task_id, await token(task_id), OWNER, status="open")


async def test_attention_follows_dependencies_across_pages(sqlite_db):
    from vera_shared.room.task_attention import attention_map

    await queued("before")
    await queued("after", depends_on=["before"])
    await queued("broken", depends_on=["gone"])
    async with get_session() as db:
        db.add(RoomTaskRow(room="other", task_id="before", created_by="dot", status="done"))
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "after"))
        now = datetime(2026, 12, 26)
        assert (await attention_map(db, [row], now))["main", "after"].state == "unassigned"
        seen = (await attention_map(db, [row], now, for_display=True))["main", "after"]
        assert seen.state == "waiting" and "завершения" in seen.label_ru
    rows = await by_id()
    assert rows["broken"]["attention"]["state"] == "blocked"
    assert rows["after"]["attention"]["state"] == "waiting"
    await set_row("before", status="cancelled")
    assert (await by_id())["after"]["attention"]["state"] == "blocked"
    await set_row("before", status="done")
    assert (await by_id())["after"]["attention"]["state"] == "unassigned"
    assert (await r.room_task_next(CLAUDE))["task"]["task_id"] == "after"


async def test_display_keeps_a_typed_external_wait_in_its_own_work_cycle(sqlite_db) -> None:
    from dashboard.console.queue_view import queue_item
    from dashboard.tasks_service import TaskItem
    from vera_shared.room.task_attention import attention_map
    from vera_shared.room.task_events import record_event
    from vera_shared.room.task_update import update_held

    now = datetime(2026, 12, 27, 4)
    fence = 4
    decision_owner = "Server_Dispatcher"
    ci = {"repo": "muai", "pr": 121, "check": "quality", "head_sha": "a" * 40}
    keys = ("external", "ci", "legacy", "manual", "resolved", "reclaimed", "reassigned")
    async with get_session() as db:
        for task_id in keys:
            db.add(RoomTaskRow(room="main", task_id=task_id, created_by="dot", project="muai", status="open",
                               auto_pickup=False, responsible="claude",
                               fencing_token=fence + (task_id == "external"),
                               created_at=now - timedelta(days=1), updated_at=now - timedelta(minutes=2)))
        await db.flush()
        for task_id in ("external", "ci", "legacy", "resolved", "reclaimed", "reassigned"):
            facts = {"ci": ci} if task_id == "ci" else {} if task_id == "legacy" else {"decision_owner": decision_owner}
            await record_event(db, room="main", task_id=task_id, kind="waiting", agent="claude",
                               fencing_token=fence, at=now - timedelta(minutes=3), text="Подтверждение среды",
                               data={**facts, "until_seconds": 60})
            if task_id == "external":
                await record_event(db, room="main", task_id=task_id, kind="rebind", agent="claude",
                                   fencing_token=fence + 1, at=now - timedelta(seconds=150), data={"mode": "rebind"})
            if task_id == "reassigned":
                changed = await db.get(RoomTaskRow, ("main", task_id))
                changed.status, changed.lease_holder = "in_progress", "claude"
                changed.lease_until = now + timedelta(hours=1)
                await update_held(db, changed, responsible="codex")
                changed.status, changed.lease_holder, changed.lease_until = "open", None, None
            await record_event(db, room="main", task_id=task_id, kind="watchdog_action", agent="watchdog",
                               source_kind="service", fencing_token=fence + (task_id == "external"),
                               at=now - timedelta(minutes=2),
                               data={"action": "pm_requeue", "auto_pickup": False, "from": "unassigned"})
        await record_event(db, room="main", task_id="resolved", kind="wait_resolved", agent="owner",
                           source_kind="human", fencing_token=fence, at=now - timedelta(minutes=1),
                           data={"by": "owner"})
        reclaimed = await db.get(RoomTaskRow, ("main", "reclaimed"))
        reclaimed.status, reclaimed.fencing_token = "in_progress", fence + 1
        reclaimed.lease_holder, reclaimed.lease_until = "codex", now + timedelta(hours=1)
        await record_event(db, room="main", task_id="reclaimed", kind="claimed", agent="codex",
                           fencing_token=fence + 1, at=now - timedelta(minutes=1))

    async with get_session() as db:
        rows = [await db.get(RoomTaskRow, ("main", tid)) for tid in keys]
        external = rows[0]
        raw = await attention_map(db, rows, now)
        displayed = await attention_map(db, rows, now, for_display=True)
        key = ("main", "external")
        assert raw[key].state == "unassigned" and raw[key].board_stage is None
        assert displayed[key].board_stage == "waiting"
        assert displayed[key].board_action is not None and displayed[key].board_action["actor"] == decision_owner
        assert {tid: displayed["main", tid].board_stage for tid in keys} == {
            "external": "waiting", "ci": "waiting", "legacy": "new", "manual": "new",
            "resolved": "new", "reclaimed": "work", "reassigned": "new",
        }
        assert (external.status, external.lease_holder, external.lease_until, external.fencing_token) == (
            "open", None, None, fence + 1,
        )
        assert (external.waiting_until, external.waiting_reason, external.waiting_decision_owner) == (None, None, None)

        board = {tid: queue_item(TaskItem(row, displayed["main", tid]), now)
                 for tid, row in zip(keys, rows, strict=True)}
        assert board["external"].state == "unassigned" and board["external"].wait_elapsed
        assert board["external"].attention_reason == "Подтверждение среды"
        assert board["external"].waits_for.kind == "external"
        assert board["external"].waits_for.agent == decision_owner
        assert board["ci"].waits_for.kind == "ci"
        assert board["ci"].waits_for.check == "muai#121 · quality · SHA aaaaaaaaa"


async def test_post_deploy_wait_needs_proof_for_the_reviewed_head(sqlite_db) -> None:
    from dashboard.console import revision_repo
    from dashboard.console.queue_view import queue_item
    from dashboard.tasks_service import TaskItem
    from vera_shared.office.revision_snapshot import Snapshot
    from vera_shared.room.task_attention import attention_map, tasks_with_attention
    from vera_shared.room.task_events import record_event

    now = datetime(2026, 12, 27, 6)
    until = now + timedelta(hours=1)
    reviewed = "a" * 40
    owner = "Server_Dispatcher"
    reason = "Штатное подтверждение следующего запуска"
    keys = ("published", "receipt_only", "merged", "new_head", "stale", "owner",
            "missing_dependency", "next_release")
    async with get_session() as db:
        for number, task_id in enumerate(keys, 1):
            project, repo = ("aibroker", "AIbroker") if task_id == "receipt_only" else ("muai", "muai")
            waiting_reason = ("Выпуск PR https://github.com/zapleoceo/muai/pull/52"
                              if task_id == "next_release" else reason)
            db.add(RoomTaskRow(room="main", task_id=task_id, created_by="dot", project=project,
                               status="open", auto_pickup=False, responsible="claude", waiting_until=until,
                               waiting_reason=waiting_reason, waiting_decision_owner="owner" if task_id == "owner" else owner,
                               depends_on=["missing"] if task_id == "missing_dependency" else [],
                               created_at=now - timedelta(days=1), updated_at=now - timedelta(minutes=1)))
            data = {"project": project, "repo": repo, "pr": number, "sha": reviewed}
            if task_id in ("receipt_only", "next_release"):
                kind = "qa_deployed"
                data.update(merge="b" * 40, deploy=777, http=200)
            else:
                kind = "qa_passed"
                release = "merged" if task_id == "merged" else "deployed"
                checked = now - timedelta(minutes=3) if task_id == "stale" else now - timedelta(minutes=1)
                head = "c" * 40 if task_id == "new_head" else reviewed
                db.add(Snapshot(repo=repo, number=number, attempted=now, checked=checked,
                                facts={"sha": head, "state": "merged", "release": release,
                                       "tip": "b" * 40, "deploy_run": 777}))
            await record_event(db, room="main", task_id=task_id, kind=kind, agent="office-qa",
                               source_kind="service", at=now - timedelta(minutes=2), data=data)

    async with get_session() as db:
        rows = [await db.get(RoomTaskRow, ("main", task_id)) for task_id in keys]
        displayed = await attention_map(db, rows, now, for_display=True)
        cards = await tasks_with_attention(db, rows, now)
        stages = {"published": "waiting", "receipt_only": "waiting", "merged": "waiting",
                  "new_head": "waiting", "stale": "waiting", "owner": "me", "missing_dependency": "stuck",
                  "next_release": "release"}
        assert {r["task_id"]: r["attention"]["board_stage"] for r in cards} == stages
        after_snapshot_expiry = now + timedelta(minutes=20)
        published, = await tasks_with_attention(db, [rows[0]], after_snapshot_expiry)
        assert published["attention"]["board_stage"] == "waiting"
        for row in rows[:2]:
            details = displayed["main", row.task_id]
            item = queue_item(TaskItem(row, details), now)
            assert item.board_stage == "waiting" and item.board_action.actor == owner
            assert item.attention_reason == reason and item.waiting_until == until
            assert item.waits_for.agent == owner
            assert row.status == "open" and row.lease_holder is None and row.auto_pickup is False

    refreshed = now + timedelta(seconds=30)
    targets = dict(await revision_repo.pending(refreshed))
    await revision_repo.save(("muai", 1), refreshed, {"sha": reviewed, "state": "merged", "release": "running",
                                                   "tip": "d" * 40, "deploy_run": 778}, targets["muai", 1])
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "published"))
        card, = await tasks_with_attention(db, [row], refreshed)
        assert card["attention"]["board_stage"] == "waiting"

    unknown = {"sha": reviewed, "state": "merged", "release": "unverified"}
    await revision_repo.save(("AIbroker", 2), refreshed, unknown, targets["AIbroker", 2])
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "receipt_only"))
        card, = await tasks_with_attention(db, [row], refreshed)
        assert card["attention"]["board_stage"] == "waiting"
    reverted = refreshed + timedelta(seconds=30)
    await revision_repo.save(("AIbroker", 2), reverted, {**unknown, "revert_sha": "e" * 40},
                             targets["AIbroker", 2])
    async with get_session() as db:
        row = await db.get(RoomTaskRow, ("main", "receipt_only"))
        for observed_at in (reverted, reverted + timedelta(minutes=20)):
            card, = await tasks_with_attention(db, [row], observed_at)
            assert card["attention"]["board_stage"] == "stuck"
            assert card["attention"]["board_action"]["condition"] == "PR отменён в ветке выпуска"
        redeployed = reverted + timedelta(minutes=21)
        row.waiting_until = row.waiting_reason = row.waiting_decision_owner = None
        await record_event(db, room="main", task_id=row.task_id, kind="qa_deployed", agent="office-qa",
                           source_kind="service", at=redeployed,
                           data={"project": "aibroker", "repo": "AIbroker", "pr": 2, "sha": reviewed,
                                 "merge": "f" * 40, "deploy": 779, "http": 200})
        card, = await tasks_with_attention(db, [row], redeployed)
        assert card["attention"]["board_stage"] == "release"


async def test_fresh_future_wait_takes_precedence_over_old_qa_but_not_live_pipeline(sqlite_db) -> None:
    from dashboard.console.queue_view import board_view
    from vera_shared.office.revision_snapshot import Snapshot
    from vera_shared.room.task_events import record_event

    now = datetime(2026, 12, 27, 6)
    reviewed = "a" * 40
    until = now + timedelta(hours=4)
    reason = "Проверка завершена. Ждём подтверждения внешнего условия."
    update = (now - timedelta(minutes=2)).isoformat() + "Z"
    cases = {"released": "waiting", "review": "waiting", "later_qa": "waiting",
             "pinned_ci": "waiting", "explicit_release": "check",
             "active_ci": "check", "failed_ci": "stuck"}
    async with get_session() as db:
        for number, task_id in enumerate(cases, 1):
            waiting_reason = ("Выпуск PR https://github.com/zapleoceo/muai/pull/52"
                              if task_id == "explicit_release" else reason)
            db.add(RoomTaskRow(room="main", task_id=task_id, project="muai", created_by="dot",
                               responsible="codex", status="open", auto_pickup=False, waiting_until=until,
                               waiting_reason=waiting_reason, waiting_decision_owner="pm" if task_id != "pinned_ci" else None,
                               created_at=now - timedelta(days=1), updated_at=now))
            qa = "qa_submitted" if task_id in ("review", "later_qa", "pinned_ci") else "qa_passed"
            data = {"project": "muai", "repo": "muai", "pr": number, "sha": reviewed}
            wait_data = {"until_seconds": 14400, "decision_owner": "pm"} if task_id != "pinned_ci" else {
                "until_seconds": 14400, "ci": {"repo": "muai", "pr": number, "check": "quality", "head_sha": reviewed}}
            if task_id != "later_qa":
                await record_event(db, room="main", task_id=task_id, kind=qa, agent="office-qa",
                                   at=now - timedelta(minutes=4), data=data)
            await record_event(db, room="main", task_id=task_id, kind="waiting", agent="codex",
                               at=now - timedelta(minutes=3), text=waiting_reason, data=wait_data)
            await record_event(db, room="main", task_id=task_id, kind="released", agent="codex",
                               at=now - timedelta(minutes=2), data={"status": "open"})
            if task_id == "later_qa":
                await record_event(db, room="main", task_id=task_id, kind=qa, agent="office-qa",
                                   at=now - timedelta(minutes=1), data=data)
            if task_id in ("active_ci", "failed_ci"):
                failed = task_id == "failed_ci"
                db.add(Snapshot(repo="muai", number=number, attempted=now, checked=now, facts={
                    "sha": reviewed, "state": "open", "ci": "failed" if failed else "running",
                    "ci_run": number, "ci_activity": {"status": "completed" if failed else "in_progress",
                                                     "updated_at": update, "conclusion": "failure" if failed else None}}))

    board = {item.task_id: item for item in (await board_view(now)).items}
    assert {name: item.board_stage for name, item in board.items()} == cases
    for name in ("released", "review"):
        assert board[name].attention_reason == reason and board[name].waiting_until == until
        assert board[name].board_action.role == "Ожидание" and board[name].board_action.actor == "pm"
        assert board[name].waits_for.kind == "external" and board[name].waits_for.agent == "pm"
    assert board["active_ci"].board_action.role == "CI/CD"
    assert board["failed_ci"].board_action.role == "Разбор проверки"
    async with get_session() as db:
        rows = [await db.get(RoomTaskRow, ("main", task_id)) for task_id in cases]
        assert all(row.status == "open" and row.lease_holder is None and row.waiting_until == until for row in rows)


async def test_exact_pipeline_activity_overrides_only_display_deadlines(sqlite_db) -> None:
    from vera_shared.office.revision_snapshot import Snapshot
    from vera_shared.room.task_attention import attention_map
    from vera_shared.room.task_events import record_event

    now = datetime(2026, 12, 27, 6)
    reviewed = "a" * 40
    update = (now - timedelta(minutes=3)).isoformat() + "Z"
    cases = {
        "ci_live": ({"state": "open", "ci": "running", "ci_run": 51,
                     "ci_activity": {"status": "in_progress", "updated_at": update}}, "check", "CI/CD"),
        "from_report": ({"state": "open", "ci": "running", "ci_run": 58,
                         "ci_activity": {"status": "in_progress", "updated_at": update}}, "check", "CI/CD"),
        "cd_live": ({"state": "merged", "release": "running", "deploy_run": 52, "tip": "b" * 40,
                     "deploy_activity": {"status": "queued", "updated_at": update}}, "release", "CI/CD"),
        "ci_timeout": ({"state": "open", "ci": "failed", "ci_run": 53,
                        "ci_activity": {"status": "completed", "conclusion": "timed_out", "updated_at": update}},
                       "stuck", "Разбор проверки"),
        "cd_failed": ({"state": "merged", "release": "failed", "deploy_run": 54, "tip": "b" * 40,
                       "deploy_activity": {"status": "completed", "conclusion": "failure", "updated_at": update}},
                      "stuck", "Разбор проверки"),
        "old_snapshot": ({"state": "open", "ci": "running", "ci_run": 55,
                          "ci_activity": {"status": "in_progress", "updated_at": update}}, "stuck", None),
        "failed_refresh": ({"state": "open", "ci": "running", "ci_run": 59,
                            "ci_activity": {"status": "in_progress", "updated_at": update}}, "stuck", None),
        "new_head": ({"state": "open", "ci": "running", "ci_run": 56, "sha": "c" * 40,
                      "ci_activity": {"status": "in_progress", "updated_at": update}}, "stuck", None),
        "paused": ({"state": "open", "ci": "failed", "ci_run": 57,
                    "ci_activity": {"status": "completed", "conclusion": "timed_out", "updated_at": update}},
                   "paused", None),
    }
    async with get_session() as db:
        for number, (task_id, (facts, _, _)) in enumerate(cases.items(), 1):
            db.add(RoomTaskRow(room="main", task_id=task_id, project="muai", created_by="dot",
                               status="in_progress", auto_pickup=False, responsible="claude",
                               lease_holder="claude", lease_until=now + timedelta(hours=1),
                               last_progress_at=now - timedelta(hours=3),
                               last_progress_text=f"Пакет #{number} exact {reviewed}" if task_id == "from_report" else None,
                               created_at=now - timedelta(days=1), updated_at=now - timedelta(hours=3)))
            if task_id != "from_report":
                await record_event(db, room="main", task_id=task_id, kind="qa_passed", agent="office-qa",
                                   source_kind="service", at=now - timedelta(minutes=20),
                                   data={"project": "muai", "repo": "muai", "pr": number, "sha": reviewed})
            checked = now - timedelta(minutes=16 if task_id == "old_snapshot" else 1)
            attempted = now if task_id == "failed_refresh" else checked
            db.add(Snapshot(repo="muai", number=number, attempted=attempted, checked=checked,
                            facts={"sha": reviewed, **facts}))
        await record_event(db, room="main", task_id="paused", kind="paused", agent="owner",
                           source_kind="human", at=now - timedelta(minutes=1), data={"by": "owner"})

    async with get_session() as db:
        rows = [await db.get(RoomTaskRow, ("main", task_id)) for task_id in cases]
        queue = await attention_map(db, rows, now, for_display=True)
        operational = await attention_map(db, rows, now)
        for task_id, (_, stage, role) in cases.items():
            details = queue["main", task_id]
            assert details.board_stage == stage
            if role:
                assert details.board_action["role"] == role
                assert operational["main", task_id].state == "stale_progress"
            else:
                assert details.state == operational["main", task_id].state
        assert queue["main", "ci_timeout"].board_action["actor"] == "pm"
        assert "тайм-ауту" in queue["main", "ci_timeout"].label_ru


async def test_github_state_change_refreshes_the_card_and_its_waiter(sqlite_db) -> None:
    from dashboard.console.live_repo import changed_tasks
    from dashboard.console.revision_repo import save

    now = datetime(2026, 12, 27, 6)
    head = "a" * 40
    async with get_session() as db:
        db.add_all([
            RoomTaskRow(room="main", task_id="release", project="muai", created_by="dot", status="open",
                        last_progress_text=f"PR #6 exact {head}", created_at=now, updated_at=now),
            RoomTaskRow(room="main", task_id="waiter", project="muai", created_by="dot", status="open",
                        depends_on=["release"], created_at=now, updated_at=now),
        ])
    running = {"sha": head, "state": "open", "ci_run": 42, "ci": "running"}
    candidates = frozenset({("main", "release")})
    await save(("muai", 6), now + timedelta(minutes=1), running, candidates)
    async with get_session() as db:
        first, keys = await changed_tasks(db, 0, 20, now)
    assert keys == [("main", "release"), ("main", "waiter")]
    await save(("muai", 6), now + timedelta(minutes=2), running, candidates)
    async with get_session() as db:
        _, keys = await changed_tasks(db, first, 20, now)
    assert keys == []
    await save(("muai", 6), now + timedelta(minutes=3), {**running, "ci": "failed"}, candidates)
    async with get_session() as db:
        _, keys = await changed_tasks(db, first, 20, now)
        row = await db.get(RoomTaskRow, ("main", "release"))
    assert keys == [("main", "release"), ("main", "waiter")]
    assert row.updated_at == now and row.lease_holder is None


async def test_next_picks_by_priority_then_age_and_claims_with_fencing(sqlite_db):
    await queued("low", priority=3)
    await queued("urgent", priority=0)
    await queued("normal-a")
    await queued("normal-b")
    got = (await r.room_task_next(CLAUDE, session="s1", account="a1"))["task"]
    assert got["task_id"] == "urgent" and got["lease_holder"] == "claude"
    assert (got["fencing_token"], got["holder_session"]) == (2, "s1")
    order = [(await r.room_task_next(CLAUDE))["task"]["task_id"] for _ in range(3)]
    assert order == ["normal-a", "normal-b", "low"]
    assert (await r.room_task_next(CLAUDE))["task"] is None
    assert [e["kind"] for e in (await r.room_task_history("urgent"))["events"]][-1] == "claimed"


async def test_next_skips_manual_deps_pause_question_and_other_project(sqlite_db):
    await queued("manual", auto_pickup=False)
    await queued("needs-dep", depends_on=["dep"])
    await queued("missing-dep", depends_on=["ghost"])
    await queued("on-hold")
    await queued("asked")
    await queued("other", project="elsewhere")
    await r.room_task_claim("on-hold", OWNER)
    await r.room_task_state("on-hold", await token("on-hold"), OWNER, "paused", "hold")
    await r.room_task_release("on-hold", await token("on-hold"), OWNER, status="open")
    async with get_session() as s:
        s.add(RoomTaskQuestionRow(room="main", task_id="asked", asked_by="owner", question="?"))
    await r.room_task_claim("dep", CODEX)
    assert (await r.room_task_next(CLAUDE, project="vera3"))["task"] is None
    assert (await r.room_task_next(CLAUDE, project="elsewhere"))["task"]["task_id"] == "other"
    assert (await r.room_task_next(CLAUDE))["task"] is None
    await r.room_task_release("dep", 1, CODEX)
    assert (await r.room_task_next(CLAUDE))["task"]["task_id"] == "needs-dep"
    assert (await r.room_task_next(CLAUDE))["task"] is None


async def test_next_ignores_live_lease_and_takes_expired_open_task(sqlite_db):
    await queued("held")
    await r.room_task_claim("held", CODEX)
    assert (await r.room_task_next(CLAUDE))["task"] is None
    await set_row("held", status="open", lease_until=LONG_AGO)
    assert (await r.room_task_next(CLAUDE))["task"]["task_id"] == "held"


async def test_cycle_stays_out_of_pickup_until_an_edge_is_removed(sqlite_db: object) -> None:
    await queued("cycle-a", depends_on=["cycle-b"])
    await queued("cycle-b", depends_on=["cycle-a"])
    assert (await r.room_task_next(CLAUDE))["task"] is None
    await set_row("cycle-b", depends_on=[])
    assert (await r.room_task_next(CLAUDE))["task"]["task_id"] == "cycle-b"
    assert (await r.room_task_next(CODEX))["task"] is None
    await r.room_task_release("cycle-b", await token("cycle-b"), CLAUDE)
    assert (await r.room_task_next(CODEX))["task"]["task_id"] == "cycle-a"
