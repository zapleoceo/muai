"""The reviewer role end to end: real cards, transactions and engine. GitHub and the model are stand-ins."""
from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from dashboard.console import (
    office_qa,
    office_qa_github,
    office_qa_role,
    studio_broker,
)
from dashboard.console.department import roles, routing, store, worker
from dashboard.console.studio_team import state as st
from office_qa_legacy import legacy_review  # noqa: F401
from sqlalchemy import select
from test_office_qa_role import BASE, CHOICE, REPO, SHA, TREE, file, pull, run
from vera_shared.db.models_room import RoomMessageRow, RoomTaskEventRow, RoomTaskRow
from vera_shared.room import (
    qa,
    qa_broker,
    qa_queue,
    qa_source,
    qa_submit,
    qa_switch,
    qa_take,
    qa_verdict,
    tasks,
)
from vera_shared.room.task_events import record_event

pytestmark = pytest.mark.asyncio
OTHER = "9" * 40
KEY = {"room": "main", "task_id": "code"}


class GitHub:
    def __init__(self):
        self.pull, self.runs, self.diff, self.refuse, self.calls = pull(), [run()], file("a.py"), None, []
        self.bulk_without_links = set()

    def __call__(self, request):
        path = request.url.path.removeprefix("/repos/zapleoceo/muai")
        self.calls.append(path)
        if self.refuse:
            return self.refuse
        if path.endswith("/artifacts"):
            if hasattr(self, "artifacts"):
                return httpx.Response(200, json={"total_count": len(self.artifacts), "artifacts": self.artifacts})
            if getattr(self, "no_receipt", False):
                return httpx.Response(200, json={"total_count": 0, "artifacts": []})
            run_id = int(path.split("/")[-2])
            current = max((r for r in self.runs if r["id"] == run_id), key=lambda r: r["run_attempt"], default=run())
            proof = f"{'e'*40}-{getattr(self, 'checkout_base', BASE)}-{SHA}-{TREE}"
            artifacts = [{"name": f"qa-checkout-1-{proof}",
                          "workflow_run": {"id": run_id, "head_sha": SHA}, "expired": False}]
            if current["run_attempt"] > 1:
                artifacts = [{"name": f"qa-checkout-{current['run_attempt']}-{proof}",
                              "workflow_run": {"id": run_id, "head_sha": SHA}, "expired": False,
                              "created_at": "2026-12-27T15:44:10Z"}]
            return httpx.Response(200, json={"total_count": len(artifacts), "artifacts": artifacts})
        if path == "/git/ref/heads/master":
            return httpx.Response(200, json={"ref": "refs/heads/master", "object": {
                "type": "commit", "sha": getattr(self, "live_base", self.pull["base"]["sha"])}})
        if path.startswith("/git/commits/"):
            return httpx.Response(200, json={"sha": path.rsplit("/", 1)[1],
                                             "parents": [{"sha": getattr(self, "checkout_base", BASE)}, {"sha": SHA}],
                                             "tree": {"sha": TREE}})
        if path.endswith("/jobs"):
            if hasattr(self, "jobs"):
                jobs = self.jobs
            else:
                run_id, attempt = int(path.split("/")[-4]), int(path.split("/")[-2])
                jobs = [{"name": "docs", "run_id": run_id, "run_attempt": attempt, "head_sha": SHA,
                         "started_at": "2026-12-27T15:43:54Z", "completed_at": "2026-12-27T15:44:20Z",
                         "status": "completed", "conclusion": "success",
                         "steps": [{"name": "Run actions/checkout@v7", "conclusion": "success"}]}]
            return httpx.Response(200, json={"total_count": len(jobs), "jobs": jobs})
        if path.startswith("/compare/") and path.endswith("...master"):
            return httpx.Response(200, json={"behind_by": getattr(self, "base_behind", 0)})
        if path.startswith("/compare/"):
            assert request.headers["accept"] == "application/vnd.github.diff"
            return httpx.Response(200, text=self.diff)
        if hasattr(self, "dropped"):       # an executor's patch that left the branch; its tree is gone
            if path == "/commits" or path == "/pulls/7/commits":
                return httpx.Response(200, json=[{"sha": "pub"}, {"sha": "drop"}])
            if path.startswith("/commits/"):
                status = "added" if path.endswith("pub") else "removed"
                return httpx.Response(200, json={"files": [{"filename": self.dropped, "status": status}]})
            if path.startswith("/git/trees/"):
                return httpx.Response(404, json={})
        if path.startswith("/pulls/") and path.endswith("/files"):
            names = [line.rpartition(" b/")[2] for line in self.diff.splitlines() if line.startswith("diff --git ")]
            return httpx.Response(200, json=[{"filename": name} for name in names])
        if path.startswith("/pulls/"):
            return httpx.Response(200, json=self.pull)
        if path.startswith("/actions/workflows/"):
            exclude_links = request.url.params.get("exclude_pull_requests") == "true"
            return httpx.Response(200, json={"workflow_runs": [
                {**r, "pull_requests": []} if exclude_links or r["head_sha"] in self.bulk_without_links else r
                for r in self.runs
            ]})
        sha = request.url.params.get("head_sha")
        return httpx.Response(200, json={"workflow_runs": [r for r in self.runs if sha in (None, r["head_sha"])]})


@pytest.fixture
def github(monkeypatch):
    fake = GitHub()
    client = office_qa_github.ci_github.client
    monkeypatch.setattr(office_qa_github.ci_github, "client", lambda: client(httpx.MockTransport(fake)))
    monkeypatch.setattr(office_qa_github, "_blocked_until", 0.0)
    monkeypatch.setattr(office_qa_github, "_diffs", {})
    monkeypatch.setattr(office_qa_role, "_next_poll", {})
    return fake


@pytest.fixture
def engine(monkeypatch, sqlite_db, github):
    monkeypatch.setenv("OFFICE_QA_ENGINE", "1")
    monkeypatch.setattr(roles, "ROLES", {})
    monkeypatch.setattr(studio_broker, "request", Model().request)

    async def policy(project):
        return SimpleNamespace(allowed=True, prompt="Правила", receipt={"v": 1})
    monkeypatch.setattr(qa_broker, "policy_for", policy)
    roles.register(office_qa_role.ROLE)
    return sqlite_db


async def poll():
    office_qa_role._next_poll.clear()
    await office_qa_role.intake()


class Model:
    """The Broker: one job per key, replies in turn. A finished list of replies means the job never ends."""

    def __init__(self):
        self.replies, self.asked, self.bodies, self.jobs, self.keys = [], [], [], {}, {}

    async def request(self, path, *, post=None, key=None, **params):
        if path.startswith("queues/"):
            return {"ready": True, "no_paid": True}
        if path == "models":
            return {"data": [{"id": f"{owner}/{name}", "owned_by": owner, "billing_type": "subscription",
                              "available": True, "capabilities": ["chat:smart"]}
                             for owner, name in (("claude-sub", "claude-sonnet-5-5"), ("codex-sub", "gpt-6.1-sol"))]}
        if path != "jobs":
            return self.jobs[int(path.split("/")[1])]
        assert params == {"queue": qa_broker.QUEUE}
        if key not in self.keys:
            number = self.keys[key] = len(self.keys) + 1
            self.bodies.append(post)
            self.asked.append(json.loads(post["messages"][1]["content"]))
            job = {"job_id": number, "labels": post["labels"], "trace_id": post["trace_id"]}
            reply = self.replies.pop(0) if self.replies else None
            self.jobs[number] = job | ({"status": "done", "text": reply.text, **reply.job} if reply
                                       else {"status": "running"})
        return {"job_id": self.keys[key]}


async def last_event():
    return max(await store.rows(), key=lambda r: r["created"])


async def drive(replies, limit=60):
    """Tick the real engine until the review ends or waits twice. Pauses are skipped."""
    model = studio_broker.request.__self__
    model.replies, start, waits = replies, len(model.asked), []
    for _ in range(limit):
        await worker.tick(schedule=False)
        row = await last_event()
        if row["state"] in office_qa_role.ENDED:
            return model.asked[start:], waits
        if row.get("due"):
            if not row.get("error"):
                waits.append((datetime.fromisoformat(row["due"]) - datetime.now(UTC)).total_seconds())
                if len(waits) > 1:
                    return model.asked[start:], waits
            await store.save({**row, "due": None})
    raise AssertionError("the role does not finish")


def answer(approved=True, reason="Проверено", **job):
    body = {"model_served": CHOICE["model"], "route": {"queue": "agent.office.qa", "version": 1, "chosen": CHOICE}}
    return roles.Answer(json.dumps({"approved": approved, "reason": reason}), body | job)


async def card(db, agent="dot"):
    await tasks.open_task(**KEY, title="Fix", project="Vera", agent=agent, paths=None)
    await tasks.claim(**KEY, agent=agent, lease_seconds=5400)
    async with db() as s:
        await record_event(s, **KEY, kind="qa_required", data={"role": "developer"})


async def submit(agent="dot", token=1, sha=SHA):
    return await qa_submit.submit(**KEY, agent=agent, fencing_token=token, repo="muai", pr=7, sha=sha)


async def state():
    return (await qa_queue.instructions("main", [KEY]))["code"]["state"]


async def events(db, kind):
    async with db() as s:
        return list(await s.scalars(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == kind)
                                    .order_by(RoomTaskEventRow.id)))


async def change_holder(db, agent):
    async with db() as s:
        row = await s.get(RoomTaskRow, ("main", "code"))
        row.lease_holder, row.fencing_token = agent, row.fencing_token + 1
        return row.fencing_token


async def test_green_ci_gives_one_look_and_a_verdict(engine, github):
    await card(engine)
    await submit()
    for _ in range(3):
        await poll()
    assert await state() == "qa_running" and len(await store.rows()) == 1
    with pytest.raises(tasks.TaskBusy):  # a person cannot start the same submission in parallel
        await qa_take.take(**KEY, revision=(await events(engine, "qa_submitted"))[0].id, sha=SHA, reviewer="claude-duet")
    asked, waits = await drive([answer()])
    assert [a["diff"] for a in asked] == [github.diff] and not waits
    [passed] = await events(engine, "qa_passed")
    assert passed.data["reviewer"] == qa.WORKER and passed.data["ci"] == 29 and passed.data["ci_status"] == "success"
    assert passed.data["model_served"] == CHOICE["model"] and passed.data["policy"] == {"v": 1}
    assert (await tasks.release(**KEY, agent="dot", fencing_token=1, status="done"))["status"] == "done"


async def test_a_trial_takes_one_submission_and_ends_by_itself(engine, github, monkeypatch):
    monkeypatch.setenv("OFFICE_QA_ENGINE", f"code@{SHA}")
    await card(engine)
    await submit()
    [item] = await qa_queue.pending("main", review_only=True)
    proof = (item["revision"], 29, "b" * 40, "c" * 40)
    with pytest.raises(tasks.TaskBusy, match="движок"):  # the MCP worker leaves it alone
        await qa_take.start("main", "code", *proof)
    await poll()
    [running] = await qa_queue.pending("main", review_only=True)
    assert running["state"] == "qa_running" and qa_switch.engine_takes("code", running["state"], running)
    asked, _ = await drive([answer()])
    assert len(asked) == 1 and await state() == "qa_passed"
    assert studio_broker.request.__self__.bodies[0]["no_paid"] is True


async def test_a_failed_trial_is_not_repeated_by_the_engine(engine, github, monkeypatch):
    monkeypatch.setenv("OFFICE_QA_ENGINE", f"code@{SHA}")
    await card(engine)
    await submit()
    await poll()
    [event] = await store.rows()
    async with st.atomic():
        await store.save({**event, "state": "failed", "error": "Сбой"})
    await poll()
    assert await state() == "qa_fallback"
    [fallback] = await events(engine, "qa_fallback")
    assert "recipient" not in fallback.data and not qa_switch.engine_takes("code", fallback.kind, fallback.data)
    await poll()
    assert len(await store.rows()) == 1 and await state() == "qa_fallback"


@pytest.mark.parametrize("value", ["0", "", "code", f"other@{SHA}", f"code@{SHA[:7]}", "code@" + "f" * 40, "maybe"])
async def test_the_engine_leaves_other_submissions(engine, github, monkeypatch, value):
    monkeypatch.setenv("OFFICE_QA_ENGINE", value)
    await card(engine)
    await submit()
    await poll()
    assert await state() == "qa_submitted" and await store.rows() == []
    [item] = await qa_queue.pending("main", review_only=True)
    await qa_take.start("main", "code", item["revision"], 29, "b" * 40, "c" * 40)
    assert await state() == "qa_running"


@pytest.mark.parametrize("saved", ["queued", "sending", "running"])
async def test_a_trial_never_touches_a_saved_event_of_another_card(engine, github, monkeypatch, saved):
    model = studio_broker.request.__self__
    await card(engine)
    await submit()
    await poll()
    [old] = await store.rows()
    if saved != "queued":
        await worker.tick(schedule=False)
        old = await store.require(old["id"])
        assert old["state"] == "running"
        model.jobs[1] |= {"status": "done", "text": answer().text, **answer().job}  # a reply waits for the old event
    if saved == "sending":  # the receipt was lost: the engine would repeat this request
        async with st.atomic():
            await store.save_call({**await store.last_call(old["id"]), "state": "sent", "job_id": None})
            await store.save({**old, "state": "sending", "due": "2026-01-01T00:00:00+00:00"})
        model.keys.clear()  # a repeated request would be seen as a new body
    old, call, sent = await store.require(old["id"]), await store.last_call(old["id"]), len(model.bodies)

    monkeypatch.setitem(KEY, "task_id", "trial")
    monkeypatch.setenv("OFFICE_QA_ENGINE", f"trial@{SHA}")
    await card(engine)
    await submit()
    await poll()
    asked, _ = await drive([answer()])
    [passed] = await events(engine, "qa_passed")
    assert passed.task_id == "trial" and len(asked) == 1 and len(model.bodies) == sent + 1
    assert (await store.require(old["id"]), await store.last_call(old["id"])) == (old, call)

    monkeypatch.setenv("OFFICE_QA_ENGINE", "1")  # the full mode continues it from the same place
    await worker.tick(schedule=False)
    assert await store.require(old["id"]) != old


async def test_github_is_asked_only_for_waiting_cards_and_once_per_repository(engine, github):
    await office_qa_role.intake()
    assert github.calls == []
    github.runs = [run(status="in_progress", conclusion=None, run_started_at=datetime.now(UTC).isoformat())]
    await card(engine)
    await submit()
    for _ in range(5):
        await office_qa_role.intake()
    assert github.calls == ["/actions/workflows/deploy.yml/runs", "/pulls/7"]
    assert await state() == "qa_submitted"
    assert next(iter(office_qa_role._next_poll.values())) > time.monotonic() + 290


async def test_ci_of_muai_that_hangs_is_noted_once(engine, github):
    def going(minutes, **changes):
        started = (datetime.now(UTC) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return [run(status="in_progress", conclusion=None, run_started_at=started, **changes)]
    await card(engine)
    await submit()
    github.runs = going(85)
    await poll()
    assert not await events(engine, "ci_failed")
    github.runs = going(95)
    for _ in range(3):
        await poll()
    [note] = await events(engine, "ci_failed")
    assert "90 минут" in note.text and "runs/29" in note.text and await state() == "qa_submitted"
    github.runs = [run(conclusion="failure")]
    await poll()  # a later red result is another fact
    assert len(await events(engine, "ci_failed")) == 2


async def test_model_reads_one_instruction(engine, github):
    await card(engine)
    await submit()
    await poll()
    await drive([answer()])
    [body] = studio_broker.request.__self__.bodies
    system = body["messages"][0]["content"]
    assert system.count(qa_broker.PROMPT) == 1 and f"{qa_broker.PROMPT}\nПравила\nci — " in system
    assert body["max_tokens"] == 1500 and body["workflow"] == "office-qa"


@pytest.mark.parametrize("broken", ["model", "step"])
async def test_constant_failure_is_given_to_a_person(engine, github, monkeypatch, broken):
    await card(engine)
    await submit()
    await poll()
    if broken == "step":
        def fails(*_a):
            raise RuntimeError
        monkeypatch.setattr(office_qa_role.review, "still_current", fails)
    asked, _ = await drive([answer(model_served=None) if broken == "model" else answer() for _ in range(20)])
    assert len(asked) == (2 * office_qa_role.FAILURES if broken == "model" else 2)
    first, *_, last = studio_broker.request.__self__.bodies
    assert "subscription_models" not in first and first["no_paid"] is True
    assert last["subscription_models"] == ["codex-sub/gpt-6.1-sol"] and last["key_tier"] == "subscription"
    [fallback] = await events(engine, "qa_fallback")
    assert (await last_event())["state"] == "failed"
    assert "recipient" not in fallback.data and f"{office_qa_role.FAILURES} раз подряд" in fallback.text
    async with engine() as s:
        assert not list(await s.scalars(select(RoomMessageRow)))


async def test_the_second_model_gives_the_verdict_after_the_first_has_failed(engine, github):
    await card(engine)
    await submit()
    await poll()
    await drive([answer(model_served=None)] * office_qa_role.FAILURES + [answer(reason="Вторая модель")])
    [passed] = await events(engine, "qa_passed")
    assert "Вторая модель" in passed.text and not await events(engine, "qa_fallback")
    first, second = await events(engine, "qa_running")
    assert first.data["run"] != second.data["run"] and "вторая попытка" in second.text


async def test_broker_failures_hand_the_card_over(engine, github):
    await card(engine)
    await submit()
    await poll()
    broken = [SimpleNamespace(text="", job={"status": "error", "error_code": "timeout"}) for _ in range(9)]
    asked, _ = await drive(broken)
    assert len(asked) == 3 and (await last_event())["state"] == "failed"
    await poll()
    assert await state() == "qa_running" and not await events(engine, "qa_fallback")
    asked, _ = await drive(broken)
    assert len(asked) == 3
    await poll()
    [fallback] = await events(engine, "qa_fallback")
    assert "timeout" in fallback.text and "recipient" not in fallback.data


async def test_run_missing_from_the_list_is_read_by_sha(engine, github, monkeypatch):
    await card(engine)
    await submit()

    async def newest(repo):
        return [run(pull_requests=[]), run(head_sha=BASE)]
    monkeypatch.setattr(office_qa_github, "recent_runs", newest)
    await poll()
    assert await state() == "qa_running"


async def test_bulk_run_links_process_multiple_cards_with_one_targeted_lookup(github, monkeypatch):
    items = [{"repo": "muai", "pr": number, "sha": char * 40}
             for number, char in enumerate("abcd", start=7)]
    github.runs = [run(id=item["pr"], head_sha=item["sha"], pull_requests=[
        {"number": item["pr"], "head": {"sha": item["sha"]}, "base": {"sha": BASE}},
    ]) for item in items]
    github.bulk_without_links = {item["sha"] for item in items[2:]}
    checks = []

    async def take(item, runs):
        linked = qa_source.latest_linked_run(item, runs)
        assert linked["id"] == item["pr"]
        checks.append(item["pr"])

    monkeypatch.setattr(office_qa_role, "_take", take)
    await office_qa_role._poll("muai", items)
    assert set(checks) & {7, 8} == {7, 8}
    assert len(set(checks) & {9, 10}) == 1 and len(checks) == 3
    assert github.calls == ["/actions/workflows/deploy.yml/runs", "/actions/runs"]


async def test_unrelated_red_run_does_not_hide_green(engine, github):
    await card(engine)
    await submit()
    other = {"number": 8, "base": {"sha": BASE}, "head": {"sha": SHA}}
    github.runs = [run(), run(run_number=6, pull_requests=[other], conclusion="failure")]
    await poll()
    assert await state() == "qa_running"
    assert not await events(engine, "ci_failed")


async def test_open_pr_without_receipt_needs_manual_checkout(engine, github):
    await card(engine)
    await submit()
    github.no_receipt = True
    await poll()
    assert await events(engine, "qa_fallback")


async def test_checkout_fallback_recovers_once_when_actual_receipt_changes(engine, github):
    await card(engine)
    await submit()
    github.no_receipt = True
    await poll()
    [fallback] = await events(engine, "qa_fallback")
    # Old production rows have the original server text, but no marker.
    async with engine() as db:
        row = await db.get(RoomTaskEventRow, fallback.id)
        row.data = {k: v for k, v in row.data.items() if k != "checkout_fallback"}
        await db.commit()
    await poll()
    assert await state() == "qa_fallback" and len(await events(engine, "qa_fallback")) == 1
    github.no_receipt = False
    github.runs = [run(id=30)]
    await poll()
    assert await state() == "qa_running"
    await drive([answer()])
    [passed] = await events(engine, "qa_passed")
    assert passed.data["ci"] == 30
    await poll()
    assert len(await events(engine, "qa_running")) == 1


async def test_checkout_recovery_does_not_restart_same_proof_or_reuse_old_event(engine, github):
    await card(engine)
    await submit()
    await poll()
    [started] = await events(engine, "qa_running")
    await qa_verdict.finish(**KEY, revision=started.id, approved=None, reason="Checkout unavailable",
                            evidence={"checkout_fallback": True})
    await poll()
    assert await state() == "qa_fallback" and len(await store.rows()) == 1
    github.runs = [run(run_attempt=2)]
    await poll()
    assert await state() == "qa_running" and len(await store.rows()) == 2
    first, second = await events(engine, "qa_running")
    assert first.data["run"] != second.data["run"] and second.data["ci_attempt"] == 2


async def test_checkout_recovery_does_not_take_a_reserved_manual_review(engine, github):
    await card(engine)
    await submit()
    github.no_receipt = True
    await poll()
    [fallback] = await events(engine, "qa_fallback")
    taken = await qa_take.take(**KEY, revision=fallback.id, sha=SHA, reviewer="claude-duet")
    github.no_receipt = False
    await poll()
    assert await state() == "qa_fallback" and not await store.rows()
    assert (await qa_take.assignment(**KEY, revision=taken["revision"], reviewer="claude-duet", sha=SHA))["manual"]


async def test_a_master_that_moved_after_the_ci_does_not_stop_the_review(engine, github):
    await card(engine)
    await submit()
    github.checkout_base = "f" * 40  # the receipt, not the link or the tip of master, names the tested base
    await poll()
    assert await state() == "qa_running"
    await drive([answer()])
    [passed] = await events(engine, "qa_passed")
    assert passed.data["base"] == "f" * 40 and passed.data["tree"] == TREE
    assert f"/compare/{'f' * 40}...{SHA}" in github.calls and not await events(engine, "qa_fallback")


async def test_a_base_outside_master_is_no_proof(engine, github):
    await card(engine)
    await submit()
    github.checkout_base, github.base_behind = "f" * 40, 1
    await poll()
    assert await state() == "qa_fallback"


@pytest.mark.parametrize("obstacle", [None, "old_only", "missing_job", "missing_time", "wrong_tree", "old_time", "wrong_source", "mixed_docs"])
async def test_selective_rerun_requires_actual_job_receipts(github, obstacle):
    stamp = "2026-12-27T15:43:27Z"
    current = run(run_attempt=2, run_started_at=stamp)
    workflow = {"id": current["id"], "head_sha": SHA}
    proof = f"{'e'*40}-{BASE}-{SHA}-{TREE}"
    prior = {"name": f"qa-checkout-1-{proof}", "created_at": "2026-12-27T15:18:39Z",
             "workflow_run": workflow, "expired": False}
    name = "test-shard (1)"
    slot = hashlib.sha256(name.encode()).hexdigest()
    artifact = {"name": f"qa-checkout-v2-2-{proof}-{slot}", "created_at": "2026-12-27T15:44:10Z",
                "workflow_run": workflow, "expired": False}
    job = {"name": name, "run_id": current["id"], "run_attempt": 2, "head_sha": SHA,
           "started_at": "2026-12-27T15:43:54Z", "completed_at": "2026-12-27T16:02:16Z",
           "status": "completed", "conclusion": "success",
           "steps": [{"name": "Run actions/checkout@v7", "conclusion": "success"}]}
    inherited = {**job, "name": "docs", "started_at": "2026-12-27T15:18:33Z",
                 "completed_at": "2026-12-27T15:18:43Z"}
    github.jobs = [job, inherited]
    github.artifacts = [prior, artifact]
    if obstacle == "old_only":
        github.artifacts = [prior]
    elif obstacle == "missing_job":
        github.jobs.append({**job, "name": "test-shard (2)"})
    elif obstacle == "missing_time":
        job.pop("started_at")
    elif obstacle == "mixed_docs":
        github.artifacts.append({**prior, "name": f"qa-checkout-2-{proof.replace(TREE, 'f'*40)}"})
    elif obstacle == "wrong_tree":
        artifact["name"] = f"qa-checkout-v2-2-{proof.replace(TREE, 'f'*40)}-{slot}"
    elif obstacle == "old_time":
        artifact["created_at"] = prior["created_at"]
    elif obstacle == "wrong_source":
        artifact["workflow_run"] = {**workflow, "head_sha": BASE}
    result = await office_qa_github.checkout_proof({"repo": "muai", "sha": SHA}, current)
    assert result == ((BASE, TREE) if obstacle is None else None)


@pytest.mark.parametrize("mode", ["full", "partial", "partial_missing"])
async def test_current_docs_does_not_skip_actual_rerun_receipts(github, mode):
    current = run(run_attempt=2)
    workflow = {"id": current["id"], "head_sha": SHA}
    proof = f"{'e'*40}-{BASE}-{SHA}-{TREE}"
    start, end = "2026-12-27T15:43:54Z", "2026-12-27T15:44:20Z"
    now, before = "2026-12-27T15:44:10Z", "2026-12-27T15:18:39Z"
    receipt = {"name": f"qa-checkout-2-{proof}", "created_at": now, "workflow_run": workflow, "expired": False}
    name = "test-shard (1)"
    slot = hashlib.sha256(name.encode()).hexdigest()
    actual = {**receipt, "name": f"qa-checkout-v2-2-{proof}-{slot}"}
    job = {"name": "docs", "run_id": current["id"], "run_attempt": 2, "head_sha": SHA,
           "started_at": start, "completed_at": end, "status": "completed", "conclusion": "success",
           "steps": [{"name": "Run actions/checkout@v7", "conclusion": "success"}]}
    github.jobs = [job, {**job, "name": name}]
    github.artifacts = [receipt, actual]
    if mode.startswith("partial"):
        github.jobs.append({**job, "name": "test-shard (2)", "started_at": "2026-12-27T15:18:33Z",
                            "completed_at": "2026-12-27T15:18:43Z"})
        github.artifacts.append({**receipt, "name": f"qa-checkout-1-{proof}", "created_at": before})
    if mode == "partial_missing":
        github.artifacts.remove(actual)
    item = {"repo": "muai", "sha": SHA}
    assert await office_qa_github.checkout_proof(item, current) == (None if mode == "partial_missing" else (BASE, TREE))
    if mode == "partial":
        github.artifacts[-1]["expired"] = True
        assert await office_qa_github.checkout_proof(item, current) is None
    elif mode == "full":
        actual["expired"] = True
        assert await office_qa_github.checkout_proof(item, current) is None
        actual["expired"] = False
        receipt["workflow_run"] = {**workflow, "head_sha": BASE}
        assert await office_qa_github.checkout_proof(item, current) is None


async def test_short_preview_waits_for_new_full_checkout(engine, github, monkeypatch):
    await card(engine)
    await submit()
    github.no_receipt = True

    async def preview(_repo, current):
        return current["id"] == 29

    monkeypatch.setattr(office_qa_github, "preview_checkout", preview)
    await poll()
    assert await state() == "qa_submitted" and not await events(engine, "qa_fallback")
    github.no_receipt = False
    github.runs = [run(id=30)]
    await poll()
    await drive([answer()])
    assert (await events(engine, "qa_passed"))[0].data["ci"] == 30


async def test_preview_requires_exact_skipped_full_receipt_job(github):
    current = run()
    github.jobs = [{"name": "Tested tree receipt", "status": "completed", "conclusion": "skipped",
                    "run_id": current["id"], "head_sha": SHA, "run_attempt": 1}]
    assert await office_qa_github.preview_checkout("AIbroker", current)
    assert not await office_qa_github.preview_checkout("muai", current)
    github.jobs[0]["run_attempt"] = 2
    assert not await office_qa_github.preview_checkout("AIbroker", current)


async def test_merged_run_requires_checkout_evidence(engine, github, monkeypatch):
    await card(engine)
    await submit()

    async def landed(repo, number):
        return pull(number=7, merged=True, state="closed", landing="")

    github.runs = [run(pull_requests=[])]
    monkeypatch.setattr(office_qa_github, "pull", landed)
    await poll()
    [event] = await events(engine, "qa_fallback")
    assert "checkout" in event.text and event.data["ci"] is None


async def test_red_ci_waits_and_is_told_once(engine, github):
    await card(engine)
    await submit()
    github.runs = [run(conclusion="failure")]
    for _ in range(3):
        await poll()
    [note] = await events(engine, "ci_failed")
    assert SHA in note.text and "runs/29" in note.text and await state() == "qa_submitted"
    async with engine() as s:
        assert [m.to_agent for m in await s.scalars(select(RoomMessageRow))] == ["dot"]
    github.runs = [run(), run(id=30, run_attempt=2)]
    await poll()
    await drive([answer()])
    assert await state() == "qa_passed"


@pytest.mark.parametrize(("status", "headers", "seconds"), [
    (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "in 1800 s"}, 1790),
    (429, {"retry-after": "900"}, 900), (403, {}, 300)])
async def test_github_limit_never_rejects(engine, github, status, headers, seconds):
    if "x-ratelimit-reset" in headers:  # counted from now, not from the collection of the tests
        headers = headers | {"x-ratelimit-reset": str(int(time.time()) + 1800)}
    await card(engine)
    await submit()
    github.refuse = httpx.Response(status, headers=headers)
    await office_qa_role.intake()
    asked_once = len(github.calls)
    await poll()  # the limit is shared, other reads wait too
    assert len(github.calls) == asked_once == 1 and await state() == "qa_submitted"
    github.refuse, office_qa_github._blocked_until = None, 0.0
    await poll()
    github.refuse = httpx.Response(status, headers=headers)
    _, waits = await drive([])
    assert waits[0] >= seconds - 60 and await state() == "qa_running"
    assert not await events(engine, "qa_rejected") and not await events(engine, "qa_fallback")


async def test_large_change_and_moved_base(engine, github):
    await card(engine)
    await submit()
    await poll()
    github.diff, github.pull = file("big.py", 9000), pull()
    asked, _ = await drive([answer(reason=f"часть {n}") for n in range(20)])
    assert "".join(a["diff"] for a in asked) == github.diff and len(asked) > 2
    assert sum(c.startswith("/compare/") for c in github.calls) == 1  # all parts share one read
    [passed] = await events(engine, "qa_passed")
    assert passed.data["coverage"]["parts"] == len(asked)


async def test_change_that_became_different_is_read_again(engine, github):
    await card(engine)
    await submit()
    await poll()

    class Moving(list):
        def pop(self, index=0):
            if len(self) == 2:
                office_qa_github._diffs.clear()  # simulate a fresh read on a different worker
                github.diff = file("a.py", 2)
            return super().pop(index)
    asked, _ = await drive(Moving([answer(), answer(False, "Ошибка")]))
    assert [a["diff"] for a in asked] == [file("a.py"), file("a.py", 2)] and await state() == "qa_rejected"


async def test_unconfirmed_model_is_asked_again(engine, github):
    await card(engine)
    await submit()
    await poll()
    asked, _ = await drive([answer(model_served=None), answer()])
    assert len(asked) == 2 and await state() == "qa_passed"


async def test_ci_that_turned_red_blocks_the_verdict(engine, github):
    await card(engine)
    await submit()
    await poll()
    github.runs = [run(run_attempt=2, conclusion="failure")]
    _, waits = await drive([answer()])
    assert waits and await state() == "qa_running" and not await events(engine, "qa_passed")


async def test_closed_pull_request_returns_to_the_developer(engine, github):
    await card(engine)
    await submit()
    github.pull = pull(state="closed")
    await poll()
    assert await state() == "qa_rejected" and not await store.rows()


@pytest.mark.parametrize("started", [False, True], ids=["queued", "running"])
async def test_the_review_follows_the_last_sha_of_the_pull_request(engine, github, started):
    await card(engine)
    await submit()
    if started:
        await poll()
    github.pull = pull(head={"sha": OTHER, "repo": REPO})
    await (drive([answer()]) if started else poll())
    assert await state() == "qa_submitted" and not await events(engine, "qa_rejected")
    first, second = await events(engine, "qa_submitted")
    assert (first.data["sha"], second.data["sha"]) == (SHA, OTHER) and second.data["developer"] == "dot"
    async with engine() as s:
        assert [m.to_agent for m in await s.scalars(select(RoomMessageRow))] == ["dot"]
        row = await s.get(RoomTaskRow, ("main", "code"))
        assert {name for name, _ in (await qa_queue.authors_of(s, [row]))["code"]} == {"dot"}


async def test_a_stopped_checkout_follows_the_last_sha_too(engine, github):
    await card(engine)
    await submit()
    github.no_receipt = True
    await poll()
    assert await state() == "qa_fallback"
    github.pull = pull(head={"sha": OTHER, "repo": REPO})
    await poll()
    assert await state() == "qa_submitted"


async def test_a_draft_is_reviewed(engine, github):
    await card(engine)
    await submit()
    github.pull = pull(draft=True)
    await poll()
    await drive([answer()])
    assert await state() == "qa_passed"


async def test_a_draft_without_a_receipt_waits_for_the_full_run(engine, github):
    await card(engine)
    await submit()
    github.pull, github.no_receipt = pull(draft=True), True
    await poll()
    assert await state() == "qa_submitted"


async def test_binary_file_goes_to_a_person(engine, github):
    await card(engine)
    await submit()
    github.diff = file("a.py") + "diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n"
    github.pull = pull(files=2)
    await poll()
    await drive([answer()])
    [fallback] = await events(engine, "qa_fallback")
    assert "recipient" not in fallback.data and "i.png" in fallback.text


async def test_a_patch_removed_without_proof_is_refused_before_the_model(engine, github):
    await card(engine)
    await submit()
    github.pull = pull(head={"sha": SHA, "repo": REPO, "ref": "office/code/run-7"}, commits=2)
    github.dropped = "office-proposed/run-7.patch"
    await poll()
    asked, _ = await drive([answer()])
    assert not asked and await state() == "qa_rejected"
    [rejected] = await events(engine, "qa_rejected")
    assert "office-proposed/" in rejected.text


@pytest.mark.parametrize("changed", ["pr", "base", "tree", "ci", "ci_attempt"])
async def test_same_commit_on_another_pull_or_tree_needs_fresh_review(engine, github, changed):
    await card(engine)
    await submit()
    await poll()
    await drive([answer(False, "Ошибка в расчёте")])
    [first] = await events(engine, "qa_rejected")
    data = first.data
    proof = {k: data[k] for k in ("pr", "base", "tree", "ci", "ci_attempt")}
    proof[changed] = proof[changed] + 1 if changed in {"pr", "ci", "ci_attempt"} else "f" * 40
    assert await qa_queue.prior_verdict(**KEY, repo=data["repo"], sha=data["sha"], developer="codex", **proof) is None


async def test_same_sha_of_a_new_holder_keeps_the_verdict(engine, github):
    await card(engine)
    await submit()
    await poll()
    await drive([answer(False, "Ошибка в расчёте")])
    token = await change_holder(engine, "codex")
    pending = await submit("codex", token)
    assert pending["status"] == "qa_submitted"
    assert (await submit("codex", token))["revision"] == pending["revision"]
    await poll()
    first, carried = await events(engine, "qa_rejected")
    assert carried.data["developer"] == "codex" and carried.data["carried_from"] == first.id
    assert "Ошибка в расчёте" in carried.text and len(await store.rows()) == 1


async def test_same_run_id_with_new_attempt_requires_fresh_review(engine, github):
    await card(engine)
    await submit()
    await poll()
    await drive([answer()])
    [first] = await events(engine, "qa_passed")
    assert first.data["ci_attempt"] == 1
    token = await change_holder(engine, "codex")
    await submit("codex", token)
    github.runs = [run(run_attempt=2)]
    await poll()
    assert await state() == "qa_running" and len(await events(engine, "qa_passed")) == 1
    await drive([answer()])
    _, second = await events(engine, "qa_passed")
    assert second.data["ci_attempt"] == 2 and "carried_from" not in second.data


async def test_green_rerun_during_review_does_not_authorize_old_attempt(engine, github):
    await card(engine)
    await submit()
    await poll()
    github.runs = [run(run_attempt=2)]
    await drive([answer()])
    assert await state() == "qa_submitted" and not await events(engine, "qa_passed")
    await poll()
    await drive([answer()])
    [passed] = await events(engine, "qa_passed")
    assert passed.data["ci_attempt"] == 2


async def test_verdict_of_a_person_is_not_carried_to_that_person(engine, github):
    await card(engine)
    revision = (await submit())["revision"]
    taken = await qa_take.take(**KEY, revision=revision, sha=SHA, reviewer="claude-duet")
    await qa_verdict.finish(**KEY, revision=taken["revision"], approved=True, reason="Смотрел", reviewer="claude-duet",
                            evidence={"sha": SHA, "ci": 29, "ci_status": "success", "base": BASE})
    token = await change_holder(engine, "claude-duet")
    await submit("claude-duet", token)
    await poll()
    assert await state() == "qa_running"  # a fresh look instead of approving own review
    await drive([answer()])
    token = await change_holder(engine, "codex")
    await submit("codex", token)
    await poll()
    assert (await events(engine, "qa_passed"))[-1].data["reviewer"] == qa.WORKER


async def test_failed_engine_event_gets_one_more_attempt_and_then_a_person(engine, github):
    await card(engine)
    await submit()
    await poll()
    for expected in ("qa_running", "qa_fallback"):
        row = await last_event()
        async with st.atomic():
            await routing.record(row, "failed", "error", "x", error="Модель не ответила")
        await poll()
        assert await state() == expected
    [fallback] = await events(engine, "qa_fallback")
    assert "Модель не ответила" in fallback.text and len(await store.rows()) == 2


async def test_review_of_the_code_survives_a_new_holder(engine, github):
    await card(engine)
    await submit()
    await poll()
    token = await change_holder(engine, "codex")
    await drive([answer()])
    assert await state() == "qa_passed"
    assert (await tasks.release(**KEY, agent="codex", fencing_token=token, status="done"))["status"] == "done"


async def test_review_ends_quietly_when_the_card_moved_on(engine, github):
    await card(engine)
    await submit()
    await poll()
    async with engine() as s:
        (await s.get(RoomTaskRow, ("main", "code"))).project = "sniffer"
    asked, _ = await drive([answer()])
    assert not asked and not await events(engine, "qa_passed")
    assert (await store.rows())[0]["state"] == "done"


async def test_one_switch_keeps_a_single_reviewer(engine, github, monkeypatch):
    from vera_mcp import qa_worker
    checked = []

    async def check(*args, **kwargs):
        checked.append(args)
        return {"status": "qa_running"}
    monkeypatch.setattr(qa_worker.qa_broker, "check", check)
    client = office_qa_github.ci_github.client
    monkeypatch.setattr(qa_worker.ci_github, "client", client)
    cutoff = qa.next_hour(qa.utc_naive_now())
    await card(engine)
    rev = (await submit())["revision"]
    # on: the worker starts nothing, a direct start is refused too
    await qa_worker.review_pass(cutoff)
    assert not checked
    with pytest.raises(tasks.TaskBusy):
        await qa_take.start(**KEY, revision=rev, ci=None, base=BASE, tree=None)
    # off: the engine takes nothing, the worker reviews as before
    monkeypatch.setenv("OFFICE_QA_ENGINE", "0")
    calls = len(github.calls)
    await poll()
    assert len(github.calls) == calls and not await store.rows()
    await qa_worker.review_pass(cutoff)
    assert len(checked) == 1
    # a job the worker had already sent is finished by the worker after the switch
    started, _, _ = await qa_take.start(**KEY, revision=rev, ci=None, base=BASE, tree=None)
    await qa_take.remember_job("main", "code", started, 123, {"v": 1})
    monkeypatch.setenv("OFFICE_QA_ENGINE", "1")
    await poll()
    assert not await store.rows()
    await qa_worker.review_pass()
    assert len(checked) == 2


async def test_start_lost_by_the_worker_is_taken_over(engine, github, monkeypatch):
    await card(engine)
    rev = (await submit())["revision"]
    monkeypatch.setenv("OFFICE_QA_ENGINE", "0")
    await qa_take.start(**KEY, revision=rev, ci=None, base=BASE, tree=None)  # restarted before it sent the job
    monkeypatch.setenv("OFFICE_QA_ENGINE", "1")
    await poll()
    assert not await store.rows()  # may still be working
    async with engine() as s:
        event = await s.scalar(select(RoomTaskEventRow).where(RoomTaskEventRow.kind == "qa_running"))
        event.at -= qa.timedelta(minutes=6)
    await poll()
    await drive([answer()])
    assert await state() == "qa_passed"


async def test_the_console_never_starts_the_role(monkeypatch):
    from dashboard.app import app
    monkeypatch.setenv("OFFICE_QA_ENGINE", "1")
    assert app and "pm" in roles.ROLES and office_qa_role.ID not in roles.ROLES
    assert office_qa.PART == 60_000


async def test_a_spent_quota_waits_for_the_reset_and_keeps_the_lease(engine, github):
    await card(engine)
    await submit()
    await poll()
    async with engine() as s:
        (await s.get(RoomTaskRow, ("main", "code"))).lease_until = qa.utc_naive_now() + timedelta(minutes=5)
    reset = datetime.now(UTC) + timedelta(days=3)
    spent = SimpleNamespace(text=None, job={"status": "error", "error_code": "quota_exhausted",
                                            "retry_at": reset.isoformat()})
    await drive([spent, answer()])
    assert await state() == "qa_passed" and not await events(engine, "qa_fallback")
    async with engine() as s:
        assert (await s.get(RoomTaskRow, ("main", "code"))).lease_until > qa.utc_naive_now() + timedelta(minutes=80)
