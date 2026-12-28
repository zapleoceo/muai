"""Server review reads exact code and wakes on submission."""
import asyncio

import httpx
import pytest
from vera_mcp import qa_worker

pytestmark = pytest.mark.asyncio
BASE = "b" * 40
HEAD = "a" * 40
PATCH = "diff --git a/code.py b/code.py\n--- a/code.py\n+++ b/code.py\n@@ -1 +1 @@\n-return 0\n+return 1\n"
ITEM = {"state": "qa_submitted", "task_id": "code", "repo": "muai", "pr": 7, "sha": HEAD,
        "revision": 12, "job": None, "ci": None, "tree": None, "base": None}


def pull(head=HEAD):
    repo = {"full_name": "zapleoceo/muai"}
    return {"state": "open", "draft": False, "changed_files": 1,
            "base": {"ref": "master", "sha": BASE, "repo": repo},
            "head": {"sha": head, "repo": repo}}


async def test_review_sends_only_diff_of_confirmed_revision(monkeypatch):
    requests = []
    started = []

    def github(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/pulls/7"):
            return httpx.Response(200, json=pull())
        if request.url.path.endswith("/pulls/7/files"):
            return httpx.Response(200, json=[{"filename": "code.py"}])
        assert request.headers["accept"] == "application/vnd.github.diff"
        return httpx.Response(200, text=PATCH)

    async def pending(room, after, *, review_only, urgent_only, cutoff, reservations):
        assert room == "main" and after == 0 and review_only
        return [ITEM]

    async def check(*args, verify):
        started.append(args)
        return {"status": "qa_running"}

    monkeypatch.setattr(qa_worker.qa_queue, "pending", pending)
    monkeypatch.setattr(qa_worker.qa_broker, "check", check)
    client = qa_worker.ci_github.client
    monkeypatch.setattr(qa_worker.ci_github, "client", lambda: client(httpx.MockTransport(github)))
    assert await qa_worker.review_pass() == 5
    assert requests == ["/repos/zapleoceo/muai/pulls/7", "/repos/zapleoceo/muai/pulls/7/files",
                        f"/repos/zapleoceo/muai/compare/{BASE}...{HEAD}", "/repos/zapleoceo/muai/pulls/7"]
    assert started == [("main", "code", 12, None, BASE, None, PATCH)]


async def test_stale_pr_cannot_be_read_as_the_submitted_revision():
    calls = []

    def github(request):
        calls.append(request.url.path)
        return httpx.Response(200, json=pull(head="c" * 40))

    async with qa_worker.ci_github.client(httpx.MockTransport(github)) as client:
        with pytest.raises(qa_worker.ReviewSourceMismatch):
            await qa_worker.review_diff(client, ITEM)
    assert calls == ["/repos/zapleoceo/muai/pulls/7"]


@pytest.mark.parametrize(("branch", "event", "workflow", "head", "landed", "error"), [
    ("main", "pull_request", "ci", HEAD, True, None),
    ("master", "pull_request", "ci", HEAD, True, "нужен PR в main"),
    ("main", "push", "ci", HEAD, True, "Нужен завершённый CI"),
    ("main", "pull_request", "deploy", HEAD, True, "Нужен завершённый CI"),
    ("main", "pull_request", "ci", BASE, True, "Нужен завершённый CI"),
    ("main", "pull_request", "ci", HEAD, False, "нет в main"),
])
async def test_veranda_review_requires_exact_pr_ci_and_merge_in_main(monkeypatch, branch, event,
                                                                   workflow, head, landed, error):
    repo = {"full_name": "zapleoceo/veranda_my"}
    source = "/repos/zapleoceo/veranda_my"
    merge = "c" * 40

    def github(request):
        path = request.url.path
        if path == f"{source}/actions/runs/29":
            return httpx.Response(200, json={
                "id": 29, "head_sha": head, "head_commit": {"tree_id": "d"*40}, "head_repository": repo, "event": event,
                "path": f".github/workflows/{workflow}.yml", "status": "completed", "conclusion": "success",
            })
        if path == f"{source}/pulls/7":
            return httpx.Response(200, json={
                "number": 7, "state": "closed", "merged": True, "draft": False, "merge_commit_sha": merge,
                "head": {"sha": HEAD, "repo": repo}, "base": {"ref": branch, "sha": BASE, "repo": repo},
            })
        assert path == f"{source}/compare/{HEAD}...main"
        commits = [{"sha": merge, "commit": {"message": "Merge pull request #7"}}] if landed else []
        return httpx.Response(200, json={"total_commits": len(commits), "behind_by": 0, "commits": commits})

    client = qa_worker.ci_github.client
    monkeypatch.setattr(qa_worker.ci_github, "client", lambda: client(httpx.MockTransport(github)))
    item = {**ITEM, "repo": "veranda_my"}
    if error:
        with pytest.raises(qa_worker.ReviewSourceMismatch, match=error):
            await qa_worker.manual_proof(item, 29, True)
        return
    assert await qa_worker.manual_proof(item, 29, True) == {
        "ci": 29, "sha": HEAD, "base": BASE, "ci_status": "success", "tree": "d"*40,
    }


async def test_idle_reviewer_wakes_without_a_periodic_pass(monkeypatch):
    calls = asyncio.Queue()

    async def idle(cutoff):
        calls.put_nowait(cutoff)

    monkeypatch.setattr(qa_worker, "review_pass", idle)
    async with qa_worker.review_running():
        first = await asyncio.wait_for(calls.get(), 1)
        assert first.minute == first.second == first.microsecond == 0
        assert calls.empty()
        qa_worker.wake_review()
        assert await asyncio.wait_for(calls.get(), 1) is None
        assert calls.empty()


async def test_urgent_wake_preserves_batch_retry_and_next_hour(monkeypatch):
    from datetime import datetime, timedelta

    now = datetime(2026, 12, 20, 8, 45)
    elapsed = 0
    calls = asyncio.Queue()

    async def review(cutoff):
        calls.put_nowait(cutoff)
        return 30 if cutoff else None

    monkeypatch.setattr(qa_worker, "monotonic", lambda: elapsed)
    monkeypatch.setattr(qa_worker, "utc_naive_now", lambda: now)
    monkeypatch.setattr(qa_worker, "review_pass", review)
    async with qa_worker.review_running():
        first = await asyncio.wait_for(calls.get(), 1)
        assert first == now.replace(minute=0)
        qa_worker.wake_review()
        assert await asyncio.wait_for(calls.get(), 1) is None
        elapsed = 30
        qa_worker.wake_review()
        assert await asyncio.wait_for(calls.get(), 2) == first
        now += timedelta(hours=1)
        qa_worker.wake_review()
        assert await asyncio.wait_for(calls.get(), 1) == now.replace(minute=0)


@pytest.mark.parametrize("changed_files", [1, 0], ids=["patch-in-diff", "patch-in-history"])
async def test_manual_approval_is_refused_while_a_proposal_patch_is_unapplied(monkeypatch, changed_files):
    repo = {"full_name": "zapleoceo/muai"}

    def github(request):
        path = request.url.path
        if path.endswith("/actions/runs/29"):
            return httpx.Response(200, json={
                "id": 29, "head_sha": HEAD, "head_repository": repo, "event": "pull_request",
                "path": ".github/workflows/deploy.yml", "status": "completed", "conclusion": "success"})
        if path.endswith("/pulls/7/files"):
            assert changed_files
            return httpx.Response(200, json=[{"filename": "office-proposed/run-7.patch", "status": "added"}])
        return httpx.Response(200, json={
            "number": 7, "state": "open", "draft": False, "changed_files": changed_files, "commits": 2,
            "head": {"sha": HEAD, "ref": "office/muai/run-7", "repo": repo},
            "base": {"ref": "master", "sha": BASE, "repo": repo}})

    async def dropped(_http, _item, current):
        assert current["commits"] == 2 and current["head"]["ref"] == "office/muai/run-7"
        return None if current["changed_files"] else "неприменённый патч в истории PR"

    client = qa_worker.ci_github.client
    monkeypatch.setattr(qa_worker.ci_github, "client", lambda: client(httpx.MockTransport(github)))
    monkeypatch.setattr(qa_worker, "_dropped_proposal", dropped)
    with pytest.raises(qa_worker.ReviewSourceMismatch, match="неприменённый патч"):
        await qa_worker.manual_proof(ITEM, 29, True)
