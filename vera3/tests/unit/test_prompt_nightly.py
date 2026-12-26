"""Review windows and checkpoints use the real Studio transaction on SQLite."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console import (
    prompt_catalog,
    prompt_feedback_collect,
    prompt_proposals,
    prompt_review,
)
from dashboard.console import prompt_nightly as worker
from dashboard.console.studio_team import state

pytestmark = pytest.mark.asyncio
END = datetime(2026, 12, 20, 20)  # 03:00 ICT on Dec 21


def note(i, project="vera"):
    return {"id": str(i), "kind": "answer", "project": project, "agents": ["dispatcher"],
            "feedback": f"Correction {i}", "context": f"Private {i}", "evidence": f"#inbox:{i}"}


def prompt(key):
    return {"key": key, "label": key, "kind": key.split(":")[0], "text": f"Body {key}", "rev": "r1"}


@pytest.fixture
def deps(monkeypatch):
    now = [END]
    monkeypatch.setattr(worker, "utc_naive_now", lambda: now[0])
    collect = AsyncMock(return_value=[note(1)])
    catalog = AsyncMock(return_value=[prompt("rules:common")])
    ask = AsyncMock(return_value={"targets": []})
    propose = AsyncMock(return_value="saved")
    monkeypatch.setattr(prompt_feedback_collect, "collect_feedback", collect)
    monkeypatch.setattr(prompt_catalog, "list_prompts", catalog)
    monkeypatch.setattr(prompt_review, "ask", ask)
    monkeypatch.setattr(prompt_proposals, "propose", propose)
    return now, collect, catalog, ask, propose


async def test_boundary_dedup_and_missing_nights(sqlite_db, deps):
    now, collect, catalog, ask, _ = deps
    collect.return_value = []
    now[0] = END - timedelta(seconds=1)
    await worker.tick()
    collect.assert_not_awaited()
    now[0] = END
    await asyncio.gather(worker.tick(), worker.tick())
    await worker.tick()
    collect.assert_awaited_once_with(END - worker.DAY, END)
    now[0] += 2 * worker.DAY
    for _ in range(3):
        await worker.tick()
    assert [call.args for call in collect.await_args_list] == [
        (END + worker.DAY * (i - 1), END + worker.DAY * i) for i in range(3)]
    catalog.assert_not_awaited()
    ask.assert_not_awaited()


async def test_matching_evidence_and_owner_review_including_analyst(sqlite_db, deps):
    _, collect, catalog, ask, propose = deps
    collect.return_value = [note(1), note(1), note(2, "other"), note(3, "vera")]
    project = prompt("project:vera")
    catalog.return_value = [project, prompt("tool:vera:nightly-analyst"), prompt("project:sim"),
                            prompt("rules:common"), {**prompt("agent:pm"), "text": ""}]
    ask.side_effect = [{"targets": [{"key": "project:vera", "ids": ["1", "2", "99"]},
                                    {"key": "project:sim", "ids": ["1"]}]},
                       {"reason": "short", "text": "New"}]
    await worker.tick()
    (stage, first), (second_stage, second) = (call.args for call in ask.await_args_list)
    assert stage == "select" and second_stage == "propose"
    assert "Body" not in str(first) and "Private" not in str(first)
    assert [p["key"] for p in first["prompts"]] == [
        "project:vera", "rules:common", "tool:vera:nightly-analyst"]
    assert len(first["feedback"]) == 3
    assert [f["context"] for f in second["feedback"]] == ["Private 1"]
    assert second["prompt"]["text"] == project["text"] and "evidence" not in str(second)
    propose.assert_awaited_once_with(key="project:vera", rev="r1", prompt=project,
                                     after="New", reason="short", evidence=["#inbox:1"])


async def test_all_pages_and_no_change(sqlite_db, deps):
    _, collect, catalog, ask, propose = deps
    collect.return_value = [note(i) for i in range(19)]
    catalog.return_value = [prompt(f"agent:a{i}") for i in range(101)]
    await worker.tick()
    pairs = [(p["key"], f["id"]) for call in ask.await_args_list
             for p in call.args[1]["prompts"] for f in call.args[1]["feedback"]]
    assert len(pairs) == len(set(pairs)) == 19 * 101
    propose.assert_not_awaited()


async def test_transactional_resume_after_failed_write(sqlite_db, deps):
    now, _, catalog, ask, propose = deps
    catalog.return_value = [prompt("agent:a"), prompt("agent:b")]
    selection = {"targets": [{"key": p["key"], "ids": ["1"]} for p in catalog.return_value]}
    ask.side_effect = [selection] + [{"reason": "short", "text": "New"}] * 3

    async def save(**kwargs):
        await state.put("test", kwargs["key"], {"saved": True})
        if kwargs["key"] == "agent:b" and propose.await_count == 2:
            raise RuntimeError("rollback")

    propose.side_effect = save
    await worker.tick()
    assert await state.find("test", "agent:a")
    assert not await state.find("test", "agent:b")
    assert "Correction" not in str(await state.find(worker.KIND, END.isoformat()))
    await worker.tick()
    assert ask.await_count == 3
    now[0] += timedelta(minutes=1)
    await worker.tick()
    assert [c.kwargs["key"] for c in propose.await_args_list] == ["agent:a", "agent:b", "agent:b"]
    assert await state.find("test", "agent:b")
    assert (await state.find(worker.KIND, END.isoformat()))["state"] == "done"


async def test_expired_worker_cannot_commit(sqlite_db, deps):
    now, _, _, _, propose = deps
    first = await worker._claim()
    assert not await worker._claim()
    now[0] += worker.LEASE
    assert await worker._claim()
    with pytest.raises(worker.LostLease):
        await worker._save(first, {"key": "stale"})
    propose.assert_not_awaited()


async def test_broker_failure_does_not_block_a_new_night(sqlite_db, deps):
    now, collect, _, ask, propose = deps
    ask.side_effect = [RuntimeError(), TimeoutError(), {"targets": []}, {"targets": []}]
    await worker.tick()
    now[0] += worker.DAY
    await worker.tick()  # retry old window
    await worker.tick()  # new window while the old one backs off
    assert collect.await_args.args == (END, END + worker.DAY)
    assert (await state.find(worker.KIND, END.isoformat()))["failures"] == 2
    now[0] += timedelta(minutes=2)
    await worker.tick()
    assert collect.await_args.args == (END - worker.DAY, END)
    assert (await state.find(worker.KIND, END.isoformat()))["state"] == "done"
    propose.assert_not_awaited()


async def test_no_proposal_for_empty_answer_or_external_link(sqlite_db, deps):
    _, collect, _, ask, propose = deps
    collect.return_value = [note(1), {**note(2), "evidence": "https://external.invalid"}]
    ask.side_effect = [{"targets": [{"key": "rules:common", "ids": ["1", "2"]}]},
                       {"reason": "", "text": ""}]
    await worker.tick()
    assert [f["id"] for f in ask.await_args.args[1]["feedback"]] == ["1"]
    propose.assert_not_awaited()


async def test_night_records_a_pending_draft_only(sqlite_db, monkeypatch):
    from vera_shared.llm import nightly_analyst

    monkeypatch.setattr(worker, "utc_naive_now", lambda: END)
    monkeypatch.setattr(prompt_feedback_collect, "collect_feedback", AsyncMock(return_value=[note(1)]))
    monkeypatch.setattr(prompt_catalog, "list_prompts", AsyncMock(return_value=[prompt("rules:common")]))
    save = AsyncMock()
    monkeypatch.setattr(prompt_catalog, "save_prompt", save)
    broker = AsyncMock(side_effect=[
        '{"targets":[{"key":"rules:common","ids":["1"]}]}',
        '{"reason":"Добавить проверку","text":"Проверь результат."}',
    ])
    monkeypatch.setattr(nightly_analyst, "_request", broker)
    await worker.tick()
    await worker.tick()
    assert broker.await_count == 2
    [proposal] = await state.rows(prompt_proposals.KIND)
    assert proposal["state"] == "pending"
    assert proposal["before"] == "Body rules:common"
    assert proposal["after"] == "Проверь результат."
    assert proposal["evidence"] == ["#inbox:1"]
    save.assert_not_awaited()


async def test_one_combined_proposal_across_pages_and_resume(sqlite_db, deps):
    now, collect, _, ask, propose = deps
    collect.return_value = [note(i) for i in range(51)] + [{**note(0), "id": "copy", "evidence": "#event:1"}]
    rounds = []

    async def respond(stage, data):
        ids = [row["id"] for row in data["feedback"]]
        if stage == "select":
            return {"targets": [{"key": "rules:common", "ids": ids}]}
        rounds.append((ids, data["prompt"]["text"]))
        if len(rounds) == 2:
            raise TimeoutError
        return {"text": f"Revision {len(rounds)}", "reason": "Reason"}

    ask.side_effect = respond
    await worker.tick()
    propose.assert_not_awaited()
    now[0] += timedelta(minutes=1)
    await worker.tick()
    assert rounds == [([str(i) for i in range(50)], "Body rules:common"),
                      (["50"], "Revision 1"), (["50"], "Revision 1")]
    propose.assert_awaited_once()
    assert propose.await_args.kwargs["after"] == "Revision 3"
    assert len(propose.await_args.kwargs["evidence"]) == 52
    assert "draft" not in await state.find(worker.KIND, END.isoformat())
