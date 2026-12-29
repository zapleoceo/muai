"""Explicit post-release return keeps native code QA evidence while reopening PM selection."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from dashboard.console import waits
from dashboard.pm_supervision import _signals
from vera_mcp import room_tools
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.pm_owner_choice import ISSUED, awaits_pick, policy_for
from vera_shared.office.revision_snapshot import Snapshot
from vera_shared.room import qa, qa_queue, task_metadata
from vera_shared.room.free_cards import free_cards
from vera_shared.room.qa_release import require_review
from vera_shared.room.review_guard import VERIFICATION_SLOT, under_review
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.room.tasks import TaskBusy
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
SHA = "a" * 40


async def _card(db, kind="qa_passed", release="deployed", project="muai", **fields):
    now = utc_naive_now()
    repo = "veranda_my" if project == "veranda" else "muai"
    async with db() as s:
        row = RoomTaskRow(room="main", task_id="t1", title="Released", created_by="office_dashboard",
                          project=project, status="open", auto_pickup=True, responsible="PM",
                          **fields)
        s.add(row)
        s.add(ConsoleStudioItemRow(kind="office_pm", id="t1", body={
            "stage": "ТЗ выдано", "access_required": [], "goal": "original", "responsible": "old",
            "executor_principal": "old", "executor_instance": "prior", "executor_epoch": 1}))
        await record_event(s, room="main", task_id="t1", kind="review", agent="developer")
        e = await record_event(s, room="main", task_id="t1", kind=kind, agent="office-qa",
                               data={"project": project, "repo": repo, "pr": 123, "sha": SHA,
                                     "review": "PASS", "ci_status": "success", "reviewer": "office-qa",
                                     "ci": 123, "ci_attempt": 1, "base": "c"*40, "tree": "d"*40},
                               at=now - timedelta(minutes=2), source_kind="service")
        s.add(Snapshot(repo=repo, number=123, attempted=now, checked=now,
                       facts={"sha": SHA, "state": "merged", "release": release,
                              "deploy_run": 1234, "tip": "b"*40}))
        await record_event(s, room="main", task_id="t1", kind="released", agent="dot",
                           data={"status": "open"})
        await s.flush()
        return e.id, row.updated_at.isoformat()


async def _return(revision, stamp, agent="dot"):
    return await task_metadata.correct_metadata(room="main", task_id="t1", agent=agent,
                                                expected_updated_at=stamp, reason="owner-approved parity check",
                                                responsible="PM", next_action="Read-only parity",
                                                verification_from_revision=revision)


@pytest.mark.parametrize("project", ["muai", "veranda"])
async def test_exact_deployed_return_selects_pm_and_blocks_stale_verdict(sqlite_db, monkeypatch, project):
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    revision, stamp = await _card(sqlite_db, project=project)
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        assert await under_review(s, row)  # the manual hand-in, not the verdict
    assert await free_cards("main") == set()
    monkeypatch.setenv("ROOM_METADATA_ENABLED", "1")
    ctx = SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": "dot"})))
    result = await room_tools.room_task_metadata_correct(
        "t1", stamp, "owner-approved parity check", ctx, responsible="PM",
        next_action="Read-only parity", verification_from_revision=revision)
    assert result["changed"]
    assert await free_cards("main") == {("t1", None)}
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        assert not await under_review(s, row)
        policy = await policy_for(s, row)
        assert awaits_pick(row, policy) is (project == "veranda")
        assert (policy["stage"], policy["executor_principal"]) == (ISSUED, None)
        assert "Read-only parity" in policy["goal"]
        assert (await s.get(ConsoleStudioItemRow, ("office_pm", "t1"))).body["goal"] == "original"
        assert (await qa.latest(s, row)).id == revision
        att = (await attention_map(s, [row], utc_naive_now(), for_display=True))[("main", "t1")]
        assert att.board_stage == "new"
        assert "Фактическая проверка" in att.board_action["condition"]
        row.status, row.lease_holder, row.lease_until = "in_progress", "verifier", utc_naive_now() + timedelta(minutes=10)
        await s.flush()
        assert await waits._reviews(s, [row]) == {}
        assert (await _signals(s, "main", ["t1"])).get("t1", {}).get("stage") is None
        with pytest.raises(TaskBusy, match="отдельная фактическая проверка"):
            await qa._current(s, "main", "t1", revision, ("qa_passed",))
        with pytest.raises(TaskBusy, match="Сдайте итоговый SHA"):
            await require_review(s, row)
    assert await qa_queue.pending("main") == []
    assert await qa_queue.instructions("main", [{"task_id": "t1"}]) == {}
    # A genuinely new submission re-enters normal review; the old marker cannot
    # suppress it. This is not an invitation to create new code for this task.
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        await record_event(s, room="main", task_id="t1", kind="qa_submitted", agent="verifier",
                           data={"project": project, "sha": "e"*40})
        assert not await under_review(s, row)
        assert (await attention_map(s, [row], utc_naive_now(), for_display=True))[("main", "t1")].board_stage == "check"


@pytest.mark.parametrize(("kind", "release"), [
    ("qa_fallback", "deployed"), ("qa_rejected", "deployed"),
    ("qa_running", "deployed"), ("qa_passed", "unverified"),
])
async def test_refuses_unaccepted_or_unverified(sqlite_db, kind, release):
    revision, stamp = await _card(sqlite_db, kind, release)
    with pytest.raises(TaskBusy):
        await _return(revision, stamp)


async def test_wrong_actor_and_active_wait_refused(sqlite_db):
    revision, stamp = await _card(sqlite_db, waiting_reason="External")
    with pytest.raises(TaskBusy, match="dot actor"):
        await _return(revision, stamp, agent="other")
    with pytest.raises(TaskBusy, match="eligible"):
        await _return(revision, stamp)


async def test_cas_and_owner_pause_refused(sqlite_db):
    revision, stamp = await _card(sqlite_db)
    with pytest.raises(TaskBusy, match="changed since"):
        await _return(revision, "stale")
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="t1", kind="paused", agent="owner",
                           source_kind="human", data={"by": "owner"})
    with pytest.raises(TaskBusy):
        await _return(revision, stamp)


async def test_new_manual_review_preserved(sqlite_db):
    revision, stamp = await _card(sqlite_db)
    async with sqlite_db() as s:
        await record_event(s, room="main", task_id="t1", kind="review", agent="developer")
    with pytest.raises(TaskBusy, match="new manual review"):
        await _return(revision, stamp)


async def test_failed_newer_snapshot_refresh_is_not_fresh(sqlite_db):
    revision, stamp = await _card(sqlite_db)
    async with sqlite_db() as s:
        snapshot = await s.get(Snapshot, ("muai", 123))
        snapshot.attempted = snapshot.checked + timedelta(seconds=1)
    with pytest.raises(TaskBusy, match="fresh exact deployed"):
        await _return(revision, stamp)



@pytest.mark.parametrize("case", ["bool", "number", "leading_zero", "negative", "decimal", "dict", "null"])
async def test_malformed_marker_cannot_clear_qa(sqlite_db, case):
    revision, _ = await _card(sqlite_db)
    bad_revision = {"bool": True, "number": revision, "leading_zero": f"0{revision}",
                    "negative": f"-{revision}", "decimal": f"{revision}.0", "dict": {}, "null": None}[case]
    async with sqlite_db() as s:
        row = await s.get(RoomTaskRow, ("main", "t1"))
        await record_event(s, room="main", task_id="t1", kind="metadata_updated", agent="dot",
                           source_kind="agent", data={VERIFICATION_SLOT: {"qa_revision": bad_revision}})
        assert await under_review(s, row)
