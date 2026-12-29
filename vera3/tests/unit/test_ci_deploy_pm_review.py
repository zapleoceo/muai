"""An observed later edit needs independent verification and the regular PM estimate."""
from __future__ import annotations

import pytest
from dashboard.console import office_pm
from dashboard.console.studio_team import state as st
from sqlalchemy import select
from test_office_ci_incident_close import (
    CARD,
    MERGE,
    card,
    change,
    github,
    incident,
    rows,
)
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.office import fitness
from vera_shared.office.mail_intake import ci_close, ci_github, ci_resolve
from vera_shared.office.pm_estimates import MISSING_ESTIMATE
from vera_shared.office.pm_intake import KIND
from vera_shared.office.pm_owner_choice import CHOOSING
from vera_shared.room import qa_no_code, tasks
from vera_shared.room.claim_gate import check_new_lease
from vera_shared.room.task_events import record_event
from vera_shared.timeutil import utc_naive_now

__all__ = ["github"]
pytestmark = pytest.mark.asyncio
HEAD = "ef" * 20


async def setup_sim(db, api, **fields):
    await incident(db, api)
    async with db() as s:
        failure = await s.scalar(select(Event).where(Event.kind == "ci_failed"))
        failure.data = dict(failure.data, repo=ci_resolve.SIM)
    await change(project="SIM", **fields)
    doc = await st.require(KIND, CARD)
    await st.put(KIND, CARD, dict(doc, project="SIM"))
    api.path = ".github/workflows/ci.yml"
    api.pull["base"] = {"ref": "main", "repo": {"default_branch": "main"}}
    api.sim_log = ("2026-12-28T16:07:14Z ##[group]Run SSH\ncat /var/www/sim/REVISION\n##[endgroup]\n"
                   f"2026-12-28T16:07:30.6890710Z {HEAD}\n2026-12-28T16:07:30.6941666Z ##[group]Run cleanup\n")
    api.at_head = "22" * 20
    api.merge()
    api.green[0]["head_branch"] = "main"
    api.newest = list(api.green)


async def test_drift_requires_actual_pm_estimate(sqlite_db, github, monkeypatch):
    from office_pm_helpers import listening, pm_turn, quota, subscription
    from test_inbox_dispatch import add
    from test_pm_complexity import SONNET, _profile

    monkeypatch.setenv("OFFICE_SELF_PICKUP", "sim")
    broker = subscription(monkeypatch, registered=False)
    await setup_sim(sqlite_db, github)
    original = await card(sqlite_db)
    async with sqlite_db() as s:
        assert (await fitness.card_needs(s, original)).code
    old = await st.require(KIND, CARD)
    await st.put(KIND, CARD, dict(old, estimate_draft="Implement the old fix"))
    async with ci_github.client(github.transport()) as http:
        assert await ci_resolve.resolve(http, ci_resolve.SIM, (191,), ((15, 1),), (1,)) is None
    assert (await ci_close.run_once(github.transport()))["pm_review"] == 1
    doc = await st.require(KIND, CARD)
    assert doc["state"] == "queued" and doc["estimate_pending"] and not doc.get("work_estimate")
    assert not doc.get("estimate_draft")
    assert doc["ci_deploy_review"] == {"repo": ci_resolve.SIM, "pr": 191, "run_id": 100, "attempt": 1,
                                       "deployed": HEAD, "merge": MERGE, "changed_paths": 1,
                                       "ci_event_id": doc["ci_event_id"]}
    row = await card(sqlite_db)
    assert row.status == "open" and not row.auto_pickup and row.waiting_reason == MISSING_ESTIMATE
    async with sqlite_db() as s:
        refusal = await check_new_lease(s, row, utc_naive_now(), agent="test", via="claim")
        assert refusal.code == "pm_estimate_pending"
    assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
    assert await st.require(KIND, CARD) == doc
    await pm_turn()
    assert broker.await_count == 1
    result = await st.require(KIND, CARD)
    assert not result["estimate_pending"] and result["work_estimate"]["hours"] == 2.5
    assert result["work_estimate"]["reason"] and result["qa_required"]
    assert doc["goal"] in result["brief"] and "штатный CI/CD" not in result["brief"]
    row = await card(sqlite_db)
    assert row.status == "open" and row.auto_pickup and not row.lease_holder
    async with sqlite_db() as s:
        needs = await fitness.card_needs(s, row)
        assert not needs.code and needs.project == "SIM"

    async def check_pick(_db, _now, project, goal, *, needs, **_changes):
        assert project == "SIM" and "PR #191" in goal
        assert needs is not None and not needs.code and needs.project == "SIM"
        return {}

    with monkeypatch.context() as check_first_pick:
        check_first_pick.setenv("OFFICE_SELF_PICKUP", "muai")
        check_first_pick.setattr(office_pm.selection, "pm_routes", check_pick)
        async with sqlite_db() as s:
            assert await office_pm.executor(s, result) is None

    assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
    events = await rows(sqlite_db, Event, Event.kind == "metadata_updated")
    assert sum(e.data.get("action") == "ci_deploy_review" for e in events) == 1
    key = {"room": "main", "task_id": CARD}
    await add(sqlite_db, listening(_profile("Live", SONNET), utc_naive_now()), quota("Live"))
    await tasks.claim(**key, agent="dot", session="Live", lease_seconds=900)
    with pytest.raises(tasks.TaskBusy, match="room_task_qa_no_code"):
        await tasks.release(**key, agent="dot", fencing_token=1, status="done")
    await qa_no_code.confirm_no_code(**key, reviewer="claude-duet", reason="Выпуск сверен без изменения кода.")
    await tasks.release(**key, agent="dot", fencing_token=1, status="done")
    assert (await card(sqlite_db)).status == "done"


@pytest.mark.parametrize("case", ["sim", "muai", "newer_failed", "reassigned", "owner"])
async def test_drift_reframes_unclaimed_pm_brief(sqlite_db, github, monkeypatch, case):
    async def no_route(*_args):
        return None

    monkeypatch.setattr(office_pm, "executor", no_route)
    if case == "sim":
        await setup_sim(sqlite_db, github)
    else:
        await incident(sqlite_db, github)
        github.at_head = "22" * 20
        github.merge()
        github.newest = [dict(github.green[0], conclusion="failure")] if case == "newer_failed" else github.green
    before = await card(sqlite_db)
    next_action = "Found the previous deployment receipt"
    await change(next_action=next_action)
    pending = await st.require(KIND, CARD)
    issued = dict(pending, brief="Implement the original fix", complexity="normal", models=[],
                  qa_required=True, decision_reason="CI incident",
                  work_estimate={"hours": 1.5, "reason": "Investigate the failed job"})
    async with st.atomic(), st._use() as s:
        await record_event(s, room="main", task_id=CARD, kind="metadata_updated", agent="reviewer",
                           source_kind="agent", data={
                               "before": {"next_action": before.next_action, "responsible": "PM"},
                               "after": {"next_action": next_action, "responsible": "PM"},
                           })
        await office_pm.issue(s, issued)
        if case != "sim":
            await record_event(s, room="main", task_id=CARD, kind="metadata_updated",
                               agent="owner" if case == "owner" else "dot", source_kind="agent",
                               data={"before": {"next_action": next_action,
                                                "responsible": "Other" if case == "reassigned" else "PM"},
                                     "after": {"next_action": "Verify later deployment", "responsible": "PM"}})
        await record_event(s, room="main", task_id=CARD, kind="metadata_updated", agent="watchdog",
                           source_kind="service", data={"action": "pm_followup"})
    issued = await st.require(KIND, CARD)
    assert issued["stage"] == CHOOSING and not issued["estimate_pending"]
    before = await card(sqlite_db)
    assert before.auto_pickup and before.estimate_hours is None and before.fencing_token == 0
    if case in {"newer_failed", "reassigned", "owner"}:
        assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
        assert await st.require(KIND, CARD) == issued
        return

    assert (await ci_close.run_once(github.transport()))["pm_review"] == 1
    review = await st.require(KIND, CARD)
    after = await card(sqlite_db)
    assert after.status == "open" and not after.auto_pickup and after.fencing_token == 0
    assert after.waiting_reason == MISSING_ESTIMATE and after.next_action == review["goal"]
    assert review["state"] == "queued" and review["estimate_pending"] and review["work_estimate"] is None
    assert review["brief"] is None and review["attempts"] == issued["attempts"] + 1
    assert review["ci_deploy_review"]["ci_event_id"] == issued["ci_event_id"]
    assert "room_task_qa_no_code" in review["goal"]
    async with sqlite_db() as s:
        refusal = await check_new_lease(s, after, utc_naive_now(), agent="test", via="claim")
        assert refusal.code == "pm_estimate_pending"
    assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
    assert await st.require(KIND, CARD) == review


@pytest.mark.parametrize("state", ["queued", "cancelled", "failed"])
async def test_pm_engine_ownership(sqlite_db, github, monkeypatch, state):
    from dashboard.console import pm_brief_role
    from dashboard.console.department import store
    from office_pm_helpers import subscription

    broker = subscription(monkeypatch, registered=False)
    await setup_sim(sqlite_db, github)
    await pm_brief_role.intake()
    doc = await st.require(KIND, CARD)
    run = await store.require(doc["engine"])
    await store.save(dict(run, state=state))
    result = await ci_close.run_once(github.transport())
    after = await st.require(KIND, CARD)
    if state == "failed":
        assert result["pm_review"] == 1 and not after["engine"] and after["attempts"] == doc["attempts"] + 1
    else:
        assert result["unresolved"] == 1 and after == doc
    broker.assert_not_awaited()


@pytest.mark.parametrize("case", ["dry", "no_receipt", "incomplete", "diverged", "source", "lease",
                                  "handoff", "owner", "running", "estimated", "stale", "ambiguous"])
async def test_no_route_without_complete_proof_and_free_card(sqlite_db, github, monkeypatch, case):
    fields = {"lease": {"lease_holder": "agent", "fencing_token": 1}, "handoff": {"pending_handoff_to": "agent"},
              "owner": {"waiting_decision_owner": "owner"},
              "ambiguous": {"refs": [{"kind": "url", "ref": "https://github.com/zapleoceo/sim/pull/192"}]}}
    await setup_sim(sqlite_db, github, **fields.get(case, {}))
    if case == "dry":
        monkeypatch.setenv("OFFICE_MAIL_INTAKE", "dry")
    if case == "no_receipt":
        github.sim_log = None
    if case == "incomplete":
        github.pull["changed_files"] = 2
    if case == "diverged":
        github.compare = "diverged"
    edits = {"source": {"ci_source_task_id": "other"}, "running": {"state": "running"},
             "estimated": {"estimate_pending": False}, "stale": {"ci_event_id": 0}}
    doc = await st.require(KIND, CARD)
    await st.put(KIND, CARD, dict(doc, **edits.get(case, {})))
    before = await st.require(KIND, CARD)
    assert (await ci_close.run_once(github.transport()))["unresolved"] == 1
    assert await st.require(KIND, CARD) == before
    assert (await card(sqlite_db)).status == "open"
