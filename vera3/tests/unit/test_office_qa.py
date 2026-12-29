"""A review is advice: it never holds a card, and an approval is not replayed after a code change."""
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.llm import subscription_route, usage_receipts
from vera_shared.room import (
    qa,
    qa_broker,
    qa_independence,
    qa_no_code,
    qa_queue,
    qa_release,
    qa_submit,
    qa_take,
    qa_verdict,
    task_wait,
    tasks,
)
from vera_shared.room.task_events import record_event

pytestmark = pytest.mark.asyncio
KEY = {"task_id": "qa-test", "room": "main"}
HELD = {**KEY, "agent": "dot", "fencing_token": 1}
SHA, BASE, TREE, MERGE = ("a"*40, "b"*40, "c"*40, "d"*40)
#: Every review module that reads the clock by its own name. Before the split they all were `qa`.
CLOCKS = (qa, qa_no_code, qa_queue, qa_submit, qa_take)


def freeze(monkeypatch, at):
    """Stop the clock of the review everywhere at once, as patching the single module did before."""
    for module in CLOCKS:
        monkeypatch.setattr(module, "utc_naive_now", lambda: at)


async def test_the_clock_list_is_complete():
    """A module that reads the clock but is missing here would keep the real time in `freeze`."""
    family = (qa, qa_no_code, qa_queue, qa_release, qa_submit, qa_take, qa_verdict)
    assert {m for m in family if hasattr(m, "utc_naive_now")} == set(CLOCKS)


async def setup_dev(sqlite_db):
    await tasks.open_task(**KEY, title="Fix", project="Vera", agent="dot", paths=None)
    await tasks.claim(**KEY, agent="dot", lease_seconds=900)
    async with sqlite_db() as db:
        await record_event(db, **KEY, kind="qa_required", data={"role": "developer"})


async def submit(sha=SHA):
    return (await qa_submit.submit(**HELD, repo="muai", pr=12, sha=sha))["revision"]


async def test_review_reject_retry_deliver(sqlite_db):
    await setup_dev(sqlite_db)
    assert (await qa_queue.instructions("main", [KEY]))["qa-test"]["state"] == "qa_required"
    rev = await submit()
    assert await submit() == rev
    assert (await qa_queue.pending("main"))[0]["sha"] == SHA
    running, _, _ = await qa_take.start(**KEY, revision=rev, ci=1, base=BASE, tree=TREE)
    with pytest.raises(tasks.TaskBusy):
        await qa_take.start(**KEY, revision=rev, ci=1, base=BASE, tree=TREE)
    rejected = await qa_verdict.finish(**KEY, revision=running, approved=False, reason="Needs test")
    assert await submit() == rejected["revision"]
    assert not await qa_queue.pending("main")
    rev = await submit("e"*40)
    running, _, _ = await qa_take.start(**KEY, revision=rev, ci=2, base=BASE, tree=TREE)
    fallback = await qa_verdict.finish(**KEY, revision=running, approved=None, reason="Unavailable")
    async with sqlite_db() as db:
        messages = list(await db.scalars(select(RoomMessageRow).where(RoomMessageRow.status == "request")))
        assert not messages
    taken = await qa_take.take(**KEY, revision=fallback["revision"], sha="e"*40, reviewer="claude-duet")
    verdict = {**KEY, "revision": taken["revision"], "approved": True, "reason": "Checked",
               "evidence": {"sha": "e"*40, "ci": 2, "ci_status": "success", "base": BASE, "tree": TREE}}
    with pytest.raises(tasks.TaskBusy):
        await qa_verdict.finish(**verdict, reviewer="dot")
    passed = await qa_verdict.finish(**verdict, reviewer="claude-duet")
    with pytest.raises(tasks.TaskBusy):
        await qa_verdict.finish(**verdict, reviewer="claude-duet")
    receipt = {**KEY, "revision": passed["revision"], "sha": "e"*40, "merge": MERGE,
               "tree": TREE, "ci": 2, "deploy": 3, "probe": 200}
    for field, value in (("tree", SHA), ("ci", 1), ("probe", 403), ("sha", SHA)):
        with pytest.raises(tasks.TaskBusy):
            await qa_release.delivery(**{**receipt, field: value})
    await qa_release.delivery(**receipt)
    assert (await tasks.release(**HELD, status="done"))["status"] == "done"


@pytest.mark.parametrize(("project", "repo"), [("muai", "muai"), ("Veranda", "veranda_my")])
async def test_code_card_goes_from_claim_to_done_without_review(sqlite_db, project, repo):
    await tasks.open_task(**KEY, title="Fix", project=project, agent="dot", paths=None)
    await tasks.claim(**KEY, agent="dot", lease_seconds=900)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", KEY["task_id"]))
        row.refs = [{"kind": "pr", "ref": f"https://github.com/zapleoceo/{repo}/pull/12"}]
    assert (await tasks.release(**HELD, status="done"))["status"] == "done"
    async with sqlite_db() as db:
        assert not list(await db.scalars(select(RoomTaskEventRow.id).where(RoomTaskEventRow.kind.like("qa_%"))))


@pytest.mark.parametrize("stage", ["qa_required", "qa_submitted", "qa_running", "qa_rejected"])
async def test_an_open_review_does_not_hold_the_closing(sqlite_db, stage):
    await setup_dev(sqlite_db)
    if stage != "qa_required":
        revision = await submit()
    if stage in ("qa_running", "qa_rejected"):
        revision, _, _ = await qa_take.start(**KEY, revision=revision, ci=1, base=BASE, tree=TREE)
    if stage == "qa_rejected":
        await qa_verdict.finish(**KEY, revision=revision, approved=False, reason="Needs test")
    assert (await tasks.release(**HELD, status="done"))["status"] == "done"


async def test_logical_review_needs_no_ci_or_delivery_receipt(sqlite_db):
    await setup_dev(sqlite_db)
    rev = await submit()
    running, facts, _ = await qa_take.start(**KEY, revision=rev, ci=None, base=BASE, tree=None)
    assert facts["ci"] is None and facts["tree"] is None
    await qa_verdict.finish(**KEY, revision=running, approved=True, reason="Matches task")
    assert not await qa_queue.pending("main", review_only=True)
    assert (await tasks.release(**HELD, status="done"))["status"] == "done"


async def test_cancel_drops_review(sqlite_db):
    from vera_shared.room.task_cancel import cancel
    await setup_dev(sqlite_db)
    await submit()
    await cancel(**HELD, reason="owner cancelled")
    assert not await qa_queue.pending("main")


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


def _opencode(queue="agent.office.qa", **fields):
    model = "opencode-sub/glm-5.3"  # the Broker drops the "opencode-go/" of the CLI
    return {"provider": "opencode-sub", "model": model, "model_served": "glm-5.3",
            "route": {"queue": queue, "version": 1, "chosen": {"provider": "opencode-sub", "model": model}},
            "text": '{"approved":true,"reason":"OK"}'} | fields


async def test_opencode_is_a_subscription_like_the_others():
    approved, _, proof = qa_broker.verdict(_opencode())
    assert approved is True and proof["provider"] == "opencode-sub"
    assert subscription_route.served_by(_opencode("agent.office.pm"), "agent.office.pm")["provider"] == "opencode-sub"
    with pytest.raises(ValueError, match="unverified model"):
        subscription_route.served_by(_opencode("agent.office"), "agent.office.pm")
    assert subscription_route.only_these(("opencode-sub/glm-5.3",))["subscription_models"] == ["opencode-sub/glm-5.3"]


@pytest.mark.parametrize("fields", [
    {"route": {"queue": "agent.office.qa", "chosen": {"provider": "opencode-sub", "model": "x"}}},
    {"route": {"queue": "agent.office.qa", "version": True, "chosen": {"provider": "opencode-sub", "model": "x"}}},
    {"model_served": " "}, {"model_served": None, "model": "other"}])
async def test_opencode_verdict_keeps_the_other_checks(fields):
    with pytest.raises(ValueError, match="unverified model"):
        qa_broker.verdict(_opencode(**fields))


@pytest.mark.parametrize(("fields", "ok"), [
    ({}, True), ({"model_served": None}, True), ({"model_served": "opencode-sub/glm-5.3"}, True),
    ({"model_served": "other"}, False), ({"provider": "claude-sub"}, False)])
async def test_served_in_names_an_opencode_model(fields, ok):
    models = ("opencode-sub/glm-5.3",)
    assert subscription_route.served_in(_opencode(**fields), "agent.office.qa", models) is ok
    assert not subscription_route.served_in(_opencode("agent.office"), "agent.office.qa", models)


async def test_opencode_is_a_subscription_for_billing():
    assert usage_receipts.billing_evidence({}, "opencode-sub") == ("subscription", None)


async def test_hourly_filter_and_only_first_urgent_wakes(sqlite_db, monkeypatch):
    from vera_mcp import qa_tools
    from vera_shared.db.models_room import RoomTaskRow

    wakes = []
    monkeypatch.setattr(qa_tools, "client_of", lambda ctx: "dot")
    monkeypatch.setattr(qa_tools, "wake_review", lambda: wakes.append(True))

    async def ready(_repo: str, _pr: int, sha: str) -> tuple[str, bool]:
        return sha, False

    monkeypatch.setattr(qa_tools, "last_sha", ready)
    await setup_dev(sqlite_db)
    args = {**KEY, "ctx": None, "repo": "muai", "pr": 12, "sha": SHA, "fencing_token": 1}
    before = qa.utc_naive_now()
    cutoff = before - qa.timedelta(seconds=2)
    await qa_tools.room_task_qa_submit(**args)
    assert not wakes
    assert not await qa_queue.pending("main", urgent_only=True, review_only=True)
    assert not await qa_queue.pending("main", cutoff=cutoff, review_only=True)
    assert await qa_queue.pending("main", cutoff=qa.next_hour(before), review_only=True)
    await tasks.claim(**KEY, agent="dot", lease_seconds=60)
    await tasks.update(**HELD, extend_seconds=120)
    async with sqlite_db() as db:
        row = await db.get(RoomTaskRow, ("main", "qa-test"))
        assert row.lease_until >= before + qa_independence.LEASE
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
    assert [i["task_id"] for i in await qa_queue.pending("main", urgent_only=True)] == ["urgent"]


async def test_take_and_verify_without_broker(sqlite_db, monkeypatch):
    from vera_mcp import qa_tools, qa_worker

    await setup_dev(sqlite_db)
    rev = await submit()
    monkeypatch.setattr(qa_tools, "client_of", lambda ctx: ctx)
    assert not (await qa_tools.room_task_qa_available("dot"))["items"]
    assert [i["revision"] for i in (await qa_tools.room_task_qa_available("other"))["items"]] == [rev]
    reviewer = "claude-duet"
    available = (await qa_tools.room_task_qa_available(reviewer))["items"]
    assert [i["revision"] for i in available] == [rev]
    for who, sha in (("dot", SHA), (reviewer, BASE)):
        with pytest.raises(tasks.TaskBusy):
            await qa_tools.room_task_qa_take("qa-test", rev, sha, who)
    taken = await qa_tools.room_task_qa_take("qa-test", rev, SHA, reviewer)
    assert not await qa_queue.pending("main", review_only=True)
    assert (await qa_tools.room_task_qa_available(reviewer))["items"][0]["manual_until"] == taken["manual_until"]
    with pytest.raises(tasks.TaskBusy):
        await qa_take.start(**KEY, revision=rev, ci=None, base=BASE, tree=None)
    with pytest.raises(tasks.TaskBusy):
        await qa_take.start(**KEY, revision=taken["revision"], ci=None, base=BASE, tree=None)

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
    assert not await qa_queue.pending("main", review_only=True)
    assert not (await qa_tools.room_task_qa_available(reviewer))["items"]


async def test_manual_expiry_recovery_and_pause(sqlite_db, monkeypatch):
    from vera_shared.room.owner_task_actions import snooze_by_owner

    await setup_dev(sqlite_db)
    await tasks.update(**HELD, priority=0)
    rev = await submit()
    taken = await qa_take.take(**KEY, revision=rev, sha=SHA, reviewer="claude-duet")
    reservations = []
    assert not await qa_queue.pending("main", urgent_only=True, reservations=reservations)
    assert len(reservations) == 1
    freeze(monkeypatch, reservations[0])
    # late, but nobody else took the review: the work of the reviewer still counts
    assert await qa_take.assignment(**KEY, revision=taken["revision"], reviewer="claude-duet", sha=SHA)
    item, = await qa_queue.pending("main", urgent_only=True)
    running, data, _ = await qa_take.start(**KEY, revision=item["revision"], ci=None, base=BASE, tree=None)
    assert data["submission"] == rev and "manual" not in data
    with pytest.raises(tasks.TaskBusy, match="сейчас qa_running"):
        await qa_take.assignment(**KEY, revision=taken["revision"], reviewer="claude-duet", sha=SHA)
    await snooze_by_owner(**KEY, reason="wait", span=qa_independence.LEASE)
    assert not await qa_queue.pending("main", review_only=True)
    with pytest.raises(tasks.TaskBusy):
        await qa_verdict.finish(**KEY, revision=running, approved=True, reason="OK")


async def test_the_start_keeps_the_time_of_the_ci(sqlite_db):
    await setup_dev(sqlite_db)
    span = ["2026-12-23T10:00:00Z", "2026-12-23T10:30:00Z"]
    revision, _, _ = await qa_take.start(**KEY, revision=await submit(), ci=1, base=BASE, tree=TREE, ci_span=span)
    async with sqlite_db() as db:
        assert (await db.get(RoomTaskEventRow, revision)).data["ci_span"] == span


async def offered(author="claude"):
    """The automatic review ended without a verdict and offered the card to the reserve reviewer."""
    held = {**KEY, "agent": author, "fencing_token": 1}
    revision = (await qa_submit.submit(**held, repo="muai", pr=12, sha=SHA))["revision"]
    revision, _, _ = await qa_take.start(**KEY, revision=revision, ci=1, base=BASE, tree=TREE)
    return (await qa_verdict.finish(**KEY, revision=revision, approved=None, reason="Лимит"))["revision"]


async def card(sqlite_db):
    from vera_shared.db.models_room import RoomTaskRow
    async with sqlite_db() as db:
        return await db.get(RoomTaskRow, ("main", "qa-test"))


async def setup_author(sqlite_db, author="claude"):
    await tasks.open_task(**KEY, title="Fix", project="Vera", agent=author, paths=None)
    await tasks.claim(**KEY, agent=author, lease_seconds=14400)
    async with sqlite_db() as db:
        await record_event(db, **KEY, kind="qa_required", data={"role": "developer"})


@pytest.mark.parametrize(("reviewer", "other"), [("dot", "claude-duet"), ("codex", "dot")])
async def test_any_agent_takes_the_offer_while_the_author_waits(sqlite_db, reviewer, other):
    await setup_author(sqlite_db)
    revision = await offered()
    await task_wait.wait(**KEY, agent="claude", fencing_token=1, until_seconds=7200, reason="Вердикт ОТК")
    before = await card(sqlite_db)
    assert [i["revision"] for i in await qa_queue.pending("main", reviewer=reviewer)] == [revision]
    for who, sha in (("claude", SHA), (reviewer, BASE)):
        with pytest.raises(tasks.TaskBusy):
            await qa_take.take(**KEY, revision=revision, sha=sha, reviewer=who)
    taken = await qa_take.take(**KEY, revision=revision, sha=SHA, reviewer=reviewer)
    for who, number in ((other, revision), (other, taken["revision"]), (reviewer, taken["revision"])):
        with pytest.raises(tasks.TaskBusy):
            await qa_take.take(**KEY, revision=number, sha=SHA, reviewer=who)
    assert not await qa_queue.pending("main", reviewer=other)
    after = await card(sqlite_db)
    for field in ("lease_holder", "lease_until", "fencing_token", "waiting_until", "waiting_reason"):
        assert getattr(after, field) == getattr(before, field)
    verdict = {**KEY, "revision": taken["revision"], "approved": True, "reason": "Checked", "reviewer": reviewer}
    proof = {"sha": SHA, "ci": 2, "ci_status": "success", "base": BASE}
    with pytest.raises(tasks.TaskBusy):
        await qa_verdict.finish(**verdict, evidence={**proof, "sha": BASE})
    assert (await qa_verdict.finish(**verdict, evidence=proof))["status"] == "qa_passed"


async def test_expired_reserve_of_the_offer_starts_a_new_review(sqlite_db, monkeypatch):
    await setup_author(sqlite_db)
    revision = (await qa_submit.submit(**{**HELD, "agent": "claude"}, repo="muai", pr=12, sha=SHA))["revision"]
    failed, _, _ = await qa_take.start(**KEY, revision=revision, ci=1, base=BASE, tree=TREE, run="failed-run")
    offer = await qa_verdict.finish(**KEY, revision=failed, approved=None, reason="Лимит")
    taken = await qa_take.take(**KEY, revision=offer["revision"], sha=SHA, reviewer="dot")
    later = qa.utc_naive_now() + qa_independence.RESERVE
    freeze(monkeypatch, later)
    item, = await qa_queue.pending("main", review_only=True)
    assert (item["revision"], item["run"], item["job"]) == (taken["revision"], None, None)
    _, data, _ = await qa_take.start(**KEY, revision=item["revision"], ci=1, base=BASE, tree=TREE, run="next-run")
    assert data["submission"] == revision and data["run"] == "next-run"


async def test_author_who_is_a_reviewer_cannot_take_the_offer(sqlite_db):
    await setup_author(sqlite_db, "claude-duet")
    revision = await offered("claude-duet")
    assert not await qa_queue.pending("main", reviewer="claude-duet")
    with pytest.raises(tasks.TaskBusy):
        await qa_take.take(**KEY, revision=revision, sha=SHA, reviewer="claude-duet")
    assert (await qa_take.take(**KEY, revision=revision, sha=SHA, reviewer="dot"))["status"] == "qa_fallback"


async def test_wait_of_the_author_does_not_stop_the_review(sqlite_db):
    await setup_author(sqlite_db)
    submitted = await qa_submit.submit(**{**HELD, "agent": "claude"}, repo="muai", pr=12, sha=SHA)
    wait = {**KEY, "agent": "claude", "fencing_token": 1, "until_seconds": 7200, "reason": "Вердикт ОТК"}
    await task_wait.wait(**wait)
    assert [i["revision"] for i in await qa_queue.pending("main", review_only=True)] == [submitted["revision"]]
    running, _, _ = await qa_take.start(**KEY, revision=submitted["revision"], ci=1, base=BASE, tree=TREE, run="r")
    assert (await qa_take.running(**KEY, run="r"))[0] == running
    await task_wait.wait(**wait, decision_owner="owner")
    assert not await qa_queue.pending("main", review_only=True)
    with pytest.raises(tasks.TaskBusy, match="приостановлен"):
        await qa_take.running(**KEY, run="r")
