"""Release cannot skip review or replay approval after a code change."""
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow
from vera_shared.room import qa, qa_broker, tasks
from vera_shared.room.task_events import record_event

pytestmark = pytest.mark.asyncio
KEY = {"task_id": "qa-test", "room": "main"}
HELD = {**KEY, "agent": "dot", "fencing_token": 1}
SHA, BASE, TREE, MERGE = ("a"*40, "b"*40, "c"*40, "d"*40)


async def setup_dev(sqlite_db):
    await tasks.open_task(**KEY, title="Fix", project="Vera", agent="dot", paths=None)
    await tasks.claim(**KEY, agent="dot", lease_seconds=900)
    async with sqlite_db() as db:
        await record_event(db, **KEY, kind="qa_required", data={"role": "developer"})


async def submit(sha=SHA):
    return (await qa.submit(**HELD, repo="muai", pr=12, sha=sha))["revision"]


async def test_review_reject_retry_deliver(sqlite_db):
    await setup_dev(sqlite_db)
    assert (await qa.instructions("main", [KEY]))["qa-test"]["state"] == "qa_required"
    with pytest.raises(tasks.TaskBusy):
        await tasks.release(**HELD, status="done")
    rev = await submit()
    assert await submit() == rev
    assert (await qa.pending("main"))[0]["sha"] == SHA
    running, _, _ = await qa.start(**KEY, revision=rev, ci=1, base=BASE, tree=TREE)
    with pytest.raises(tasks.TaskBusy):
        await qa.start(**KEY, revision=rev, ci=1, base=BASE, tree=TREE)
    rejected = await qa.finish(**KEY, revision=running, approved=False, reason="Needs test")
    assert await submit() == rejected["revision"]
    assert not await qa.pending("main")
    rev = await submit("e"*40)
    running, _, _ = await qa.start(**KEY, revision=rev, ci=2, base=BASE, tree=TREE)
    fallback = await qa.finish(**KEY, revision=running, approved=None, reason="Unavailable")
    async with sqlite_db() as db:
        messages = list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "request")))
        assert [m.to_agent for m in messages] == ["claude-duet"]
    verdict = {**KEY, "revision": fallback["revision"], "approved": True, "reason": "Checked",
               "evidence": {"sha": "e"*40, "ci": 2, "ci_status": "success", "base": BASE}}
    with pytest.raises(tasks.TaskBusy):
        await qa.finish(**verdict, reviewer="dot")
    passed = await qa.finish(**verdict, reviewer="claude-duet")
    with pytest.raises(tasks.TaskBusy):
        await qa.finish(**verdict, reviewer="claude-duet")
    receipt = {**KEY, "revision": passed["revision"], "sha": "e"*40, "merge": MERGE,
               "tree": TREE, "ci": 2, "deploy": 3, "probe": 200}
    for field, value in (("tree", SHA), ("ci", 1), ("probe", 403), ("sha", SHA)):
        with pytest.raises(tasks.TaskBusy):
            await qa.delivery(**{**receipt, field: value})
    await qa.delivery(**receipt)
    assert (await tasks.release(**HELD, status="done"))["status"] == "done"


async def test_logical_review_needs_no_ci_or_delivery_receipt(sqlite_db):
    await setup_dev(sqlite_db)
    rev = await submit()
    running, facts, _ = await qa.start(**KEY, revision=rev, ci=None, base=BASE, tree=None)
    assert facts["ci"] is None and facts["tree"] is None
    with pytest.raises(tasks.TaskBusy):
        await tasks.release(**HELD, status="done")
    await qa.finish(**KEY, revision=running, approved=True, reason="Matches task")
    assert not await qa.pending("main", review_only=True)
    assert (await tasks.release(**HELD, status="done"))["status"] == "done"


async def test_cancel_drops_review(sqlite_db):
    from vera_shared.room.task_cancel import cancel
    await setup_dev(sqlite_db)
    await submit()
    await cancel(**HELD, reason="owner cancelled")
    assert not await qa.pending("main")


@pytest.mark.parametrize("provider,model,decision", [
    ("claude-sub", "claude-sonnet-5-5", "qa_passed"), ("codex-sub", "gpt-6.2-sol", "qa_rejected"),
    ("codex-sub", None, "qa_fallback")])
async def test_broker_evidence(sqlite_db, monkeypatch, provider, model, decision):
    await setup_dev(sqlite_db)
    rev = await submit()
    monkeypatch.setenv("BROKER_URL", "https://broker.invalid")
    monkeypatch.setenv("BROKER_PROJECT_KEY", "fixture")

    async def policy(project):
        return SimpleNamespace(allowed=True, prompt="Office", receipt={"v": 1})

    monkeypatch.setattr(qa_broker, "policy_for", policy)
    calls = []

    def handler(r):
        calls.append(r.url.path)
        if r.url.path.endswith("/readiness"):
            return httpx.Response(200, json={"ready": True})
        if r.method == "POST":
            import json
            request = json.loads(r.content)
            assert request["labels"]["agent"] == "otk" and "prompt_version" in request["labels"]
            assert json.loads(request["messages"][-1]["content"])["diff"]
            assert r.url.params["queue"] == "agent.office.qa"
            return httpx.Response(200, json={"job_id": 123})
        return httpx.Response(200, json={"status": "done", "model_served": model,
            "route": {"queue": "agent.office.qa", "version": 1, "chosen": {"provider": provider}},
            "text": '{"approved":true,"reason":"OK"}' if decision == "qa_passed" else
                    '{"approved":false,"reason":"Failed"}'})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    args = {**KEY, "ci": 1, "tree": TREE, "base": BASE, "diff": "diff"}
    running = await qa_broker.check(**args, revision=rev)
    result = await qa_broker.check(**args, revision=running["revision"])
    assert result["status"] == decision
    assert calls == ["/v1/queues/agent.office.qa/readiness", "/v1/jobs", "/v1/jobs/123"]


async def test_broker_selected_model_receipt_does_not_claim_served_model():
    choice = {"provider": "codex-sub", "model": "codex-sub/gpt-6.1-sol"}
    body = {**choice, "model_served": None,
            "route": {"queue": "agent.office.qa", "version": 1, "chosen": choice},
            "text": '{"approved":false,"reason":"Logic error"}'}
    approved, _, evidence = qa_broker.verdict(body)
    assert approved is False
    assert evidence["model_served"] is None and evidence["model_selected"] == choice["model"]
    with pytest.raises(ValueError, match="unverified model"):
        qa_broker.verdict({**body, "model": "another-model"})


async def test_hourly_filter_and_only_first_urgent_wakes(sqlite_db, monkeypatch):
    from vera_mcp import qa_tools
    from vera_shared.db.models_room import RoomTaskRow

    wakes = []
    monkeypatch.setattr(qa_tools, "client_of", lambda ctx: "dot")
    monkeypatch.setattr(qa_tools, "wake_review", lambda: wakes.append(True))
    await setup_dev(sqlite_db)
    args = {**KEY, "ctx": None, "repo": "muai", "pr": 12, "sha": SHA, "fencing_token": 1}
    before = qa.utc_naive_now()
    cutoff = before - qa.timedelta(seconds=2)
    await qa_tools.room_task_qa_submit(**args)
    assert not wakes
    assert not await qa.pending("main", urgent_only=True, review_only=True)
    assert not await qa.pending("main", cutoff=cutoff, review_only=True)
    assert await qa.pending("main", cutoff=qa.next_hour(before), review_only=True)
    await tasks.claim(**KEY, agent="dot", lease_seconds=60)
    await tasks.update(**HELD, extend_seconds=120)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "qa-test"))
        assert row.lease_until >= before + qa.LEASE
    await tasks.claim(room="main", task_id="urgent", agent="dot", lease_seconds=120)
    urgent = {**args, "task_id": "urgent"}
    assert (await qa_tools.room_task_qa_submit(**urgent))["status"] == "qa_not_required"
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "urgent"))
        row.priority = 0
        await record_event(db, room="main", task_id="urgent", kind="qa_required")
    result = await qa_tools.room_task_qa_submit(**urgent)
    assert await qa_tools.room_task_qa_submit(**urgent) == result
    assert wakes == [True]
    assert [i["task_id"] for i in await qa.pending("main", urgent_only=True)] == ["urgent"]


async def test_take_and_verify_without_broker(sqlite_db, monkeypatch):
    from vera_mcp import qa_tools, qa_worker

    await setup_dev(sqlite_db)
    rev = await submit()
    monkeypatch.setattr(qa_tools, "client_of", lambda ctx: ctx)
    assert not (await qa_tools.room_task_qa_available("dot"))["items"]
    with pytest.raises(tasks.TaskBusy):
        await qa_tools.room_task_qa_available("other")
    reviewer = "claude-duet"
    available = (await qa_tools.room_task_qa_available(reviewer))["items"]
    assert [i["revision"] for i in available] == [rev]
    for who, sha in (("dot", SHA), (reviewer, BASE)):
        with pytest.raises(tasks.TaskBusy):
            await qa_tools.room_task_qa_take("qa-test", rev, sha, who)
    taken = await qa_tools.room_task_qa_take("qa-test", rev, SHA, reviewer)
    assert not await qa.pending("main", review_only=True)
    assert (await qa_tools.room_task_qa_available(reviewer))["items"][0]["manual_until"] == taken["manual_until"]
    with pytest.raises(tasks.TaskBusy):
        await qa.start(**KEY, revision=rev, ci=None, base=BASE, tree=None)
    with pytest.raises(tasks.TaskBusy):
        await qa.start(**KEY, revision=taken["revision"], ci=None, base=BASE, tree=None)

    repo = {"full_name": "zapleoceo/muai"}
    run = {"id": 29, "head_repository": repo, "head_sha": SHA, "status": "completed",
           "path": ".github/workflows/deploy.yml", "event": "pull_request", "conclusion": "success"}
    head = {"repo": repo, "sha": SHA}

    def github(req):
        if req.url.path.endswith("/runs/29"):
            return httpx.Response(200, json=run)
        return httpx.Response(200, json={"head": head, "base": {"repo": repo, "sha": BASE, "ref": "master"},
                                         "state": "open", "draft": False})

    client = qa_worker.ci_github.client
    monkeypatch.setattr(qa_worker.ci_github, "client", lambda: client(httpx.MockTransport(github)))
    args = {**KEY, "revision": taken["revision"], "ctx": reviewer, "sha": SHA, "ci": 29,
            "approved": True, "reason": "Verified retry logic and tests"}
    for source, key, invalid in ((head, "sha", BASE), (run, "head_sha", BASE), (run, "conclusion", "failure"),
                                 (run, "path", ".github/workflows/docs.yml"), (run, "status", "in_progress")):
        source[key], old = invalid, source[key]
        with pytest.raises(qa_worker.ReviewSourceMismatch):
            await qa_tools.room_task_qa_verdict(**args)
        source[key] = old
    assert (await qa_tools.room_task_qa_verdict(**args))["status"] == "qa_passed"
    with pytest.raises(tasks.TaskBusy):
        await qa_tools.room_task_qa_verdict(**args)
    assert not await qa.pending("main", review_only=True)
    assert not (await qa_tools.room_task_qa_available(reviewer))["items"]


async def test_manual_expiry_recovery_and_pause(sqlite_db, monkeypatch):
    from vera_shared.room.owner_task_actions import snooze_by_owner

    await setup_dev(sqlite_db)
    await tasks.update(**HELD, priority=0)
    rev = await submit()
    taken = await qa.take(**KEY, revision=rev, sha=SHA, reviewer="claude-duet")
    reservations = []
    assert not await qa.pending("main", urgent_only=True, reservations=reservations)
    assert len(reservations) == 1
    monkeypatch.setattr(qa, "utc_naive_now", lambda: reservations[0])
    with pytest.raises(tasks.TaskBusy):
        await qa.assignment(**KEY, revision=taken["revision"], reviewer="claude-duet", sha=SHA)
    item, = await qa.pending("main", urgent_only=True)
    running, data, _ = await qa.start(**KEY, revision=item["revision"], ci=None, base=BASE, tree=None)
    assert data["submission"] == rev and "manual" not in data
    await snooze_by_owner(**KEY, reason="wait", span=qa.LEASE)
    assert not await qa.pending("main", review_only=True)
    with pytest.raises(tasks.TaskBusy):
        await qa.finish(**KEY, revision=running, approved=True, reason="OK")


async def test_the_start_keeps_the_time_of_the_ci(sqlite_db):
    await setup_dev(sqlite_db)
    span = ["2026-12-23T10:00:00Z", "2026-12-23T10:30:00Z"]
    revision, _, _ = await qa.start(**KEY, revision=await submit(), ci=1, base=BASE, tree=TREE, ci_span=span)
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskEventRow, revision)).data["ci_span"] == span
