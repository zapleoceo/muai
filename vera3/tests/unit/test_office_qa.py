"""Release cannot skip review or replay approval after a code change."""
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from vera_shared.db.models_room import RoomMessageRow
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
    verdict = {**KEY, "revision": fallback["revision"], "approved": True, "reason": "Checked"}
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
