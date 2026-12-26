"""task_update is one transaction: a refused step leaves nothing, and the answer names the step."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update
from test_session_runs import USED, receipts
from test_short_tools import CARD, office  # noqa: F401
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room import (
    owner_actions,
    session_runs,
    task_change,
    task_lifecycle,
    task_progress,
    task_take,
    task_update,
    task_wait,
    tasks,
)
from vera_shared.room.ci_wait import CiCheck
from vera_shared.room.task_errors import StaleLease, TaskBusy
from vera_shared.room.transitions import HOLDER
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.return_card import return_to_agents

pytestmark = pytest.mark.asyncio
ALL = {"run": "start", "priority": 0, "next_action": "Ship it", "extend_seconds": 7200, "progress": "Half",
       "remaining_hours": 1.5, "state": "review", "note": "Look at it", "wait_seconds": 600, "wait_reason": "Deploy"}
STEPS = [(session_runs, "run_held", "(run)"), (task_update, "update_held", "поля карточки"),
         (task_progress, "progress_held", "ход работы"), (task_progress, "set_state_held", "(state)"),
         (task_wait, "wait_held", "ожидание")]


async def stored() -> tuple[dict, list[tuple]]:
    """The whole card and its whole journal."""
    async with get_session() as db:
        card = (await db.execute(select(RoomTaskRow.__table__))).mappings().one()
        log = await db.execute(select(RoomTaskEventRow.__table__).order_by(RoomTaskEventRow.id))
        return dict(card), [tuple(row) for row in log]


async def kinds() -> list[str]:
    async with get_session() as db:
        return list(await db.scalars(select(RoomTaskEventRow.kind).order_by(RoomTaskEventRow.id)))


async def holding(o) -> dict:
    me = {"instance": await o.enter("claude", session="Laptop")}
    await o.call("claude", "task_open", **me, **CARD)
    taken = await o.call("claude", "task_claim", **me, task_id="short-1")
    return {**me, "task_id": "short-1", "fencing_token": taken["task"]["fencing_token"]}


@pytest.mark.parametrize("error", [TaskBusy("hands off"), KeyError("raw detail")], ids=["refusal", "defect"])
@pytest.mark.parametrize(("module", "name", "label"), STEPS, ids=[step[1] for step in STEPS])
async def test_a_refused_step_leaves_nothing_and_a_repeat_writes_once(
        office, monkeypatch, module, name, label, error):  # noqa: F811
    real = getattr(module, name)

    async def written_then_refused(*args, **kwargs):
        await real(*args, **kwargs)
        raise error

    async with office() as o:
        held = await holding(o)
        before = await stored()
        with monkeypatch.context() as patched:
            patched.setattr(module, name, written_then_refused)
            text = await o.refused("claude", "task_update", **held, **ALL)
        assert label in text and "ничего не записано" in text
        assert ("task_busy: hands off" in text) is isinstance(error, TaskBusy)
        assert "raw detail" not in text and "могла пройти" not in text
        assert await stored() == before
        done = await o.call("claude", "task_update", **held, **ALL)
        assert done["ok"] and done["run"]["id"] and done["waiting_until"]
    assert (await kinds()).count("progress") == 1


async def test_all_steps_are_in_the_journal_in_their_order(office):  # noqa: F811
    async with office() as o:
        held = await holding(o)
        old = len(await kinds())
        await o.call("claude", "task_update", **held, **ALL)
    assert (await kinds())[old:] == [session_runs.KIND, "metadata_updated", "progress", "review", "waiting"]
    async with get_session() as db:
        at = list(await db.scalars(select(RoomTaskEventRow.at).order_by(RoomTaskEventRow.id)))[old:]
    assert at == sorted(at), "the time of a step is its own, not the start of the transaction"


async def test_a_refused_stop_saves_no_usage(office):  # noqa: F811
    async with office() as o:
        held = await holding(o)
        await o.call("claude", "task_update", **held, run="start")
        stop = {"run": "stop", "usage": [USED], "progress": "Done"}
        text = await o.refused("claude", "task_update", **held, **stop, depends_on=["short-1"])
        assert "invalid_depends_on" in text and "поля карточки" in text
        assert await receipts() == []
        await o.call("claude", "task_update", **held, **stop)
    assert len(await receipts()) == 1 and (await kinds()).count("progress") == 1


async def test_a_lease_lost_while_github_answers_leaves_nothing(office, monkeypatch):  # noqa: F811
    seen = []

    async def pin(**ci):
        seen.append(await stored())
        async with get_session() as db:
            await db.execute(update(RoomTaskRow).values(fencing_token=RoomTaskRow.fencing_token + 1,
                                                        lease_holder="codex", holder_instance=None))
        seen.append(await stored())
        return CiCheck(ci["repo"], ci["pr"], ci["check"], "a" * 40)

    monkeypatch.setattr(task_wait, "pin", pin)
    async with office() as o:
        held = await holding(o)
        before = await stored()
        text = await o.refused("claude", "task_update", **held, **ALL,
                               wait_ci={"repo": "muai", "pr": 1, "check": "test"})
    assert "stale_lease" in text
    assert seen[0] == before, "GitHub is asked before anything is written"
    assert await stored() == seen[1]


async def test_a_late_call_with_a_check_keeps_the_whole_text(office, monkeypatch):  # noqa: F811
    async def pin(**_ci):
        raise AssertionError("a refused holder does not reach GitHub")

    monkeypatch.setattr(task_wait, "pin", pin)
    async with office() as o:
        held = await holding(o)
        await owner_actions.pause_by_owner(room="main", task_id="short-1", reason="wait")
        async with get_session() as db:
            await db.execute(update(RoomTaskRow).values(lease_until=utc_naive_now() - timedelta(minutes=5)))
        text = await o.refused("claude", "task_update", **held, **ALL,
                               wait_ci={"repo": "muai", "pr": 1, "check": "test"})
    assert "stale_lease" in text
    async with get_session() as db:
        last = await db.scalar(select(RoomTaskEventRow).order_by(RoomTaskEventRow.id.desc()).limit(1))
    assert (last.text, last.data) == ("Half\nLook at it\nDeploy", {"late_text": True})


@pytest.mark.parametrize(("step", "bad"), [
    ("fields", {"fields": {"priority": 9}}), ("fields", {"fields": {"depends_on": ["none"]}}),
    ("state", {"state": {"state": "done", "reason": "x"}}),
    ("wait", {"wait": {"until_seconds": 1, "reason": "x"}})])
async def test_bad_values_are_refused_before_the_database(monkeypatch, step, bad):
    def closed():
        raise AssertionError("the database was asked first")

    for module in (task_change, task_lifecycle, task_progress, task_take, task_update, task_wait):
        monkeypatch.setattr(module, "get_session", closed)
    card = {"room": "main", "task_id": "none", "agent": "claude", "fencing_token": 1}
    with pytest.raises(task_change.StepRefused) as refused:
        await task_change.change(**card, progress={"result": "Half"}, **bad)
    assert refused.value.step == step
    alone = {"fields": task_update.update, "state": task_progress.set_state, "wait": task_wait.wait}[step]
    with pytest.raises(ValueError):
        await alone(**card, **bad[step])


async def test_a_head_github_does_not_know_names_the_wait(office, monkeypatch):  # noqa: F811
    async def pin(**_ci):
        raise ValueError("another head")

    monkeypatch.setattr(task_wait, "pin", pin)
    async with office() as o:
        held = await holding(o)
        before = await stored()
        text = await o.refused("claude", "task_update", **held, progress="Half", wait_seconds=600, wait_reason="CI",
                               wait_ci={"repo": "muai", "pr": 1, "check": "test"})
    assert "ожидание" in text and await stored() == before


async def test_a_quota_wait_reports_and_returns_the_card(office):  # noqa: F811
    async with office() as o:
        held = await holding(o)
        back = await o.call("claude", "task_update", **held, progress="Half", wait_seconds=600,
                            wait_reason="executor_quota")
        assert back["status"] == "open" and "возвращена в очередь" in back["wait_hint"]
    assert (await kinds())[-2:] == ["progress", "released"]


async def test_a_returned_voice_request_goes_through_the_whole_change(sqlite_db):
    old = utc_naive_now() - timedelta(days=2)
    async with get_session() as db:
        db.add(RoomTaskRow(room="main", task_id="help-1", title="Request", project="muai", created_by="claude",
                           owner="codex", status="in_progress", fencing_token=1, lease_holder="codex", lease_until=old))
    assert await return_to_agents("main", "help-1", 7)
    card = {"room": "main", "task_id": "help-1"}
    before = await stored()
    with pytest.raises(StaleLease):
        await task_change.change(**card, agent="codex", fencing_token=1, progress={"result": "late"},
                                 wait={"until_seconds": 600, "reason": "executor_quota"})
    now_card, log = await stored()
    assert now_card == before[0] and "progress" not in await kinds() and len(log) >= len(before[1])
    held = await tasks.claim(**card, agent="claude", lease_seconds=600)
    done = await task_change.change(**card, agent="claude", fencing_token=held["fencing_token"],
                                    progress={"result": "Half"}, wait={"until_seconds": 600, "reason": "executor_quota"})
    assert done.task["status"] == "open" and (await kinds())[-2:] == ["progress", "released"]
    row, _ = await stored()
    assert {name: row[name] for name in HOLDER} == dict.fromkeys(HOLDER)
