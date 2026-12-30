"""Advice of the code review is neither a stage for PM nor a column of the board."""
from datetime import timedelta

import pytest
from dashboard import pm_supervision as pm
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.room import qa_submit, tasks, watchdog
from vera_shared.room.attention import Attention
from vera_shared.room.task_attention import attention_map
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
ADVICE = ("qa_submitted", "qa_running", "qa_fallback", "qa_passed", "qa_rejected")


async def _card(*kinds):
    await tasks.claim(room="main", task_id="t", agent="claude", lease_seconds=36000)
    async with get_session() as db:
        for kind in kinds:
            await record_event(db, room="main", task_id="t", kind=kind, agent="claude", fencing_token=1,
                               data={"project": "muai", "repo": "muai", "pr": 5, "sha": "a" * 40}, text="x")


async def _stage():
    async with get_session() as db:
        return (await pm._signals(db, "main", ["t"]))["t"].get("stage")


async def _column():
    async with get_session() as db:
        rows = list(await db.scalars(select(RoomTaskRow)))
        view = (await attention_map(db, rows, utc_naive_now(), for_display=True))["main", "t"]
        return view.board_stage


@pytest.mark.parametrize("kind", ADVICE)
async def test_advice_leaves_the_card_in_work(sqlite_db, kind):
    await _card(kind)
    assert await _stage() is None and await _column() == "work"


@pytest.mark.parametrize("kinds,stage", [
    (("review",), "review"), (("review", "qa_submitted"), "review"), (("review", "qa_passed"), "review"),
    (("review", "qa_rejected"), None), (("review", "progress"), None),
    (("qa_deployed",), "qa_deployed"), (("qa_deployed", "qa_submitted"), None)])
async def test_only_a_hand_in_and_a_release_are_stages(sqlite_db, kinds, stage):
    await _card(*kinds)
    assert await _stage() == stage
    assert await _column() == {"review": "check", "qa_deployed": "release", None: "work"}[stage]


async def test_a_hand_in_is_reminded_after_fifteen_minutes(sqlite_db):
    await _card("review")
    async with get_session() as db:
        row = await db.scalar(select(RoomTaskRow))
        prior = (await pm._signals(db, "main", ["t"]))["t"]
        label = Attention("in_progress", "", None, None, None)
        for minutes, due in ((14, False), (16, True)):
            now = prior["stage_at"] + timedelta(minutes=minutes)
            assert (pm._due(row, label, prior, now) is not None) is due


async def test_a_handed_in_pr_brings_no_review_and_no_reminder_about_it(sqlite_db):
    await tasks.open_task(room="main", task_id="t", title="Fix", project="muai", agent="claude", paths=None)
    await tasks.claim(room="main", task_id="t", agent="claude", lease_seconds=36000)
    answer = await qa_submit.hand_in(room="main", task_id="t", agent="claude", fencing_token=1, repo="muai", pr=5,
                                     sha="a" * 40)
    assert answer["status"] == "qa_not_required" and "автовыпуск" in answer["release"] and await _stage() is None
    start = utc_naive_now()
    for hours in (0.5, 3, 9):
        now = start + timedelta(hours=hours)
        assert not await pm.reconcile_office(now)
        assert not (await watchdog.run_once(now))["actions"]
    async with get_session() as db:
        events = list(await db.scalars(select(RoomTaskEventRow)))
        messages = list(await db.scalars(select(RoomMessageRow.body)))
        said = [e.text or "" for e in events] + messages
    assert not [e.kind for e in events if e.kind in ("watchdog_action", "lease_expired")]
    assert not messages
    assert not [e.kind for e in events if e.kind.startswith("qa_")] and not [t for t in said if "ОТК" in t]
