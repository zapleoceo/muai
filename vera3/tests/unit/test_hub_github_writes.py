"""Записи `vera/github`: основная ветка закрыта, коммит нескольких файлов, слияние только зелёного PR."""
from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from hub_github_support import (
    MUAI,
    NEW,
    OLD,
    REPO,
    SHA,
    FakeGithub,
    connector,
    ok,
    refused,
)

PULL = ("GET", f"{REPO}/pulls/7")
MERGE = ("PUT", f"{REPO}/pulls/7/merge")
RUNS = ("GET", f"{REPO}/commits/{SHA}/check-runs")
STATUS = ("GET", f"{REPO}/commits/{SHA}/status")
MERGE_ARGS = {"repo": "muai", "number": 7, "sha": SHA}
HEAD = ("GET", f"{REPO}/git/ref/heads/feat/x")


def _body(request: httpx.Request) -> Any:
    return json.loads(request.content)


def _check(name: str, conclusion: str | None, status: str = "completed") -> dict[str, Any]:
    return {"name": name, "status": status, "conclusion": conclusion}


def _pull(runs: Any, statuses: Any = None) -> FakeGithub:
    return FakeGithub({PULL: {"head": {"sha": SHA}}, RUNS: runs,
                       STATUS: statuses or {"state": "pending", "statuses": []},
                       MERGE: {"merged": True, "sha": NEW, "message": "merged"}})


@pytest.mark.asyncio
async def test_merge_waits_for_green_checks_and_sends_the_checked_head():
    fake = _pull({"check_runs": [_check("test", "success"), _check("deploy", "skipped")]},
                 {"statuses": [{"context": "ext", "state": "success"}]})
    done = await ok(fake, "pr_merge", MERGE_ARGS)
    assert done["merged"] is True and done["checks_passed"] == 3
    assert _body(fake.requests[-1]) == {"merge_method": "squash", "sha": SHA}


@pytest.mark.asyncio
async def test_merge_names_failed_and_unfinished_checks():
    fake = _pull({"check_runs": [_check("lint", "success"), _check("test", "failure"),
                                 _check("e2e", None, "in_progress"), _check("odd", "stale")]},
                 {"statuses": [{"context": "ext", "state": "pending"},
                               {"context": "old", "state": "error"}]})
    text = json.loads(await refused(fake, "pr_merge", MERGE_ARGS))
    assert text["failed"] == ["test", "odd", "old"] and text["unfinished"] == ["e2e", "ext"]
    assert fake.writes() == []


@pytest.mark.asyncio
async def test_merge_reads_every_page_of_checks():
    def runs(request: httpx.Request) -> httpx.Response:
        first = request.url.params["page"] == "1"
        rows = [_check(f"c{i}", "success") for i in range(100)] if first else [_check("last", "failure")]
        return httpx.Response(200, json={"check_runs": rows})

    fake = _pull(runs)
    assert '"failed":["last"]' in await refused(fake, "pr_merge", MERGE_ARGS)
    endless = _pull({"check_runs": [_check("c", "success")] * 100})
    assert "cannot read them all" in await refused(endless, "pr_merge", MERGE_ARGS)
    assert fake.writes() == endless.writes() == []


@pytest.mark.asyncio
async def test_merge_falls_back_to_actions_runs_and_fails_closed():
    fake = _pull((403, {"message": "Resource not accessible by personal access token"}))
    assert "Not found" in await refused(fake, "pr_merge", MERGE_ARGS)  # запуски тоже не прочитать
    fake.routes[("GET", f"{REPO}/actions/runs")] = {"workflow_runs": [_check("ci", "failure")]}
    assert '"failed":["ci"]' in await refused(fake, "pr_merge", MERGE_ARGS)
    assert fake.requests[-2].url.params["head_sha"] == SHA and fake.writes() == []
    fake.routes[("GET", f"{REPO}/actions/runs")] = {"workflow_runs": [_check("ci", "success")]}
    assert (await ok(fake, "pr_merge", MERGE_ARGS))["checks_passed"] == 1
    broken = _pull((500, {"message": "x"}))
    await refused(broken, "pr_merge", MERGE_ARGS)
    assert broken.writes() == []


@pytest.mark.asyncio
async def test_merge_refuses_a_moved_head():
    fake = _pull({"check_runs": []})
    assert SHA in await refused(fake, "pr_merge", {**MERGE_ARGS, "sha": OLD})
    assert fake.sent() == [PULL]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,extra", [
    ("file_put", {"path": "a.md", "message": "m", "content": "x"}),
    ("file_delete", {"path": "a.md", "message": "m", "sha": OLD}),
    ("commit_files", {"message": "m", "head_sha": SHA, "files": [{"path": "a", "content": "x"}]}),
    ("branch_delete", {})])
async def test_default_branch_is_never_written(name, extra):
    for branch in ("master", "Master"):
        fake = FakeGithub()
        text = await refused(fake, name, {"repo": "muai", "branch": branch, **extra})
        assert "default branch" in text and "pr_create" in text and fake.writes() == []
    for alias in ("refs/heads/master", "heads/master", "HEAD"):
        fake = FakeGithub()
        await refused(fake, name, {"repo": "muai", "branch": alias, **extra})
        assert fake.requests == []
    nameless = FakeGithub({("GET", REPO): {**MUAI, "default_branch": None}})
    await refused(nameless, name, {"repo": "muai", "branch": "feat/x", **extra})
    assert nameless.writes() == []


@pytest.mark.asyncio
async def test_workflow_files_are_out_of_reach():
    path = ".github/workflows/deploy.yml"
    base = {"repo": "muai", "branch": "feat/x", "message": "m"}
    for name, extra in (("file_put", {"path": path, "content": "x"}),
                        ("file_delete", {"path": path, "sha": OLD}),
                        ("commit_files", {"head_sha": SHA, "files": [{"path": path,
                                                                      "delete": True}]})):
        fake = FakeGithub()
        assert "Workflows right" in await refused(fake, name, {**base, **extra})
        assert fake.requests == []


@pytest.mark.asyncio
async def test_single_file_commits_go_to_a_feature_branch():
    url = f"{REPO}/contents/docs/a b.md"
    answer = {"content": {"path": "docs/a b.md", "sha": NEW}, "commit": {"sha": SHA}}
    fake = FakeGithub({("PUT", url): answer, ("DELETE", url): {"content": None,
                                                               "commit": {"sha": SHA}}})
    args = {"repo": "muai", "path": "docs/a b.md", "branch": "feat/x", "message": "m"}
    assert (await ok(fake, "file_put", {**args, "content": "привет"}))["content_sha"] == NEW
    put = fake.requests[-1]
    assert put.url.raw_path.decode().endswith("/contents/docs/a%20b.md")
    assert base64.b64decode(_body(put)["content"]).decode() == "привет"
    assert _body(put)["branch"] == "feat/x" and "sha" not in _body(put)
    assert (await ok(fake, "file_delete", {**args, "sha": OLD}))["commit_sha"] == SHA
    assert _body(fake.requests[-1])["sha"] == OLD


def _git(tree: str = NEW, **extra: Any) -> FakeGithub:
    listing = {"tree": [{"path": "run.sh", "mode": "100755"}, {"path": "old.md", "mode": "100644"},
                        {"path": "link", "mode": "120000"}], **extra}
    return FakeGithub({HEAD: {"object": {"sha": SHA}},
                       ("GET", f"{REPO}/git/commits/{SHA}"): {"tree": {"sha": OLD}},
                       ("GET", f"{REPO}/git/trees/{OLD}"): listing,
                       ("POST", f"{REPO}/git/trees"): (201, {"sha": tree}),
                       ("POST", f"{REPO}/git/commits"): (201, {"sha": "d" * 40}),
                       ("PATCH", f"{REPO}/git/refs/heads/feat/x"): {"ref": "refs/heads/feat/x"}})


def _commit(*files: dict[str, Any], head: str = SHA) -> dict[str, Any]:
    return {"repo": "muai", "branch": "feat/x", "message": "m", "head_sha": head,
            "files": list(files)}


@pytest.mark.asyncio
async def test_commit_files_keeps_modes_and_never_forces():
    fake = _git()
    done = await ok(fake, "commit_files", _commit(
        {"path": "run.sh", "content": "#!/bin/sh"}, {"path": "new.md", "content": ""},
        {"path": "old.md", "delete": True}))
    assert done["commit_sha"] == "d" * 40 and done["files"] == 3
    tree, commit, ref = (_body(r) for r in fake.requests[-3:])
    assert tree == {"base_tree": OLD, "tree": [
        {"path": "run.sh", "mode": "100755", "type": "blob", "content": "#!/bin/sh"},
        {"path": "new.md", "mode": "100644", "type": "blob", "content": ""},
        {"path": "old.md", "mode": "100644", "type": "blob", "sha": None}]}
    assert commit == {"message": "m", "tree": NEW, "parents": [SHA]}
    assert ref == {"sha": "d" * 40, "force": False}


@pytest.mark.asyncio
async def test_commit_files_refuses_before_writing():
    text = {"path": "new.md", "content": "x"}
    for fake, args, reason in (
            (_git(), _commit(text, head=OLD), "moved"),
            (_git(truncated=True), _commit(text), "too large"),
            (_git(), _commit({"path": "none.md", "delete": True}), "no such file"),
            (_git(), _commit({"path": "link", "content": "x"}), "not a plain file"),
            (_git(), _commit(text, text), "twice"), (_git(), _commit(), "1..100"),
            (_git(), _commit({**text, "delete": True}), "either content"),
            (_git(), _commit({**text, "mode": "100755"}), "each item"),
            (_git(), _commit({"path": "a", "content": "x" * 400_000},
                             {"path": "b", "content": "x" * 400_000}), "in one commit")):
        assert reason in await refused(fake, "commit_files", args)
        assert fake.writes() == []
    same = _git(tree=OLD)
    assert "nothing to commit" in await refused(same, "commit_files", _commit(text))
    assert same.writes() == [("POST", f"{REPO}/git/trees")]


@pytest.mark.asyncio
async def test_branch_create_and_delete():
    fake = FakeGithub({HEAD: {"object": {"sha": SHA}},
                       ("POST", f"{REPO}/git/refs"): (201, {"ref": "refs/heads/feat/x",
                                                            "object": {"sha": SHA}}),
                       ("DELETE", f"{REPO}/git/refs/heads/feat/x"): (204, None)})
    made = await ok(fake, "branch_create", {"repo": "muai", "branch": "feat/x", "from_sha": SHA})
    assert made["object_sha"] == SHA
    assert _body(fake.requests[-1]) == {"ref": "refs/heads/feat/x", "sha": SHA}
    gone = await ok(fake, "branch_delete", {"repo": "muai", "branch": "feat/x"})
    assert (gone["deleted_branch"], gone["head_sha"]) == ("feat/x", SHA)
    assert fake.writes()[-1] == ("DELETE", f"{REPO}/git/refs/heads/feat/x")


@pytest.mark.asyncio
async def test_repo_create_uses_the_personal_account_and_checks_the_token_owner():
    fake = FakeGithub({("POST", "/user/repos"): (201, {**MUAI, "name": "probe", "private": True})})
    assert (await ok(fake, "repo_create", {"name": "probe"}))["private"] is True
    assert fake.sent() == [("GET", "/user"), ("POST", "/user/repos")]
    assert _body(fake.requests[-1]) == {"name": "probe", "private": True, "auto_init": True}
    fake.routes[("GET", "/user")] = {"login": "someone"}
    assert "another account" in await refused(fake, "repo_create", {"name": "probe"})
    assert len(fake.writes()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args,route,body", [
    ("pr_create", {"title": "T", "head": "feat/x", "base": "master"}, ("POST", "/pulls"),
     {"title": "T", "head": "feat/x", "base": "master", "draft": False}),
    ("pr_edit", {"number": 7, "state": "closed", "body": ""}, ("PATCH", "/pulls/7"),
     {"state": "closed", "body": ""}),
    ("pr_update_branch", {"number": 7, "sha": SHA}, ("PUT", "/pulls/7/update-branch"),
     {"expected_head_sha": SHA}),
    ("pr_comment", {"number": 7, "body": "b"}, ("POST", "/issues/7/comments"), {"body": "b"}),
    ("pr_review", {"number": 7, "event": "COMMENT", "body": "b"}, ("POST", "/pulls/7/reviews"),
     {"event": "COMMENT", "body": "b"}),
    ("issue_create", {"title": "T", "labels": ["bug"]}, ("POST", "/issues"),
     {"title": "T", "labels": ["bug"]}),
    ("issue_edit", {"number": 1, "state": "closed", "state_reason": "not_planned"},
     ("PATCH", "/issues/1"), {"state": "closed", "state_reason": "not_planned"}),
    ("issue_comment", {"number": 1, "body": "b"}, ("POST", "/issues/1/comments"), {"body": "b"}),
    ("workflow_dispatch", {"workflow": "deploy.yml", "ref": "master", "inputs": {"a": "1"}},
     ("POST", "/actions/workflows/deploy.yml/dispatches"), {"ref": "master", "inputs": {"a": "1"}}),
])
async def test_write_requests_are_exact(name, args, route, body):
    method, tail = route
    fake = FakeGithub({(method, REPO + tail): (201, {"id": 1})})
    await ok(fake, name, {"repo": "muai", **args})
    assert fake.sent() == [(method, REPO + tail)] and _body(fake.requests[0]) == body


@pytest.mark.asyncio
async def test_rerun_failed_jobs_by_default_or_the_whole_run():
    run = f"{REPO}/actions/runs/9"
    fake = FakeGithub({("POST", f"{run}/rerun"): (201, {}),
                       ("POST", f"{run}/rerun-failed-jobs"): (201, {})})
    await ok(fake, "ci_rerun", {"repo": "muai", "run_id": 9})
    await ok(fake, "ci_rerun", {"repo": "muai", "run_id": 9, "failed_only": False})
    assert fake.writes() == [("POST", f"{run}/rerun-failed-jobs"), ("POST", f"{run}/rerun")]


@pytest.mark.asyncio
async def test_review_text_is_required_unless_approving():
    fake = FakeGithub({("POST", f"{REPO}/pulls/7/reviews"): {"id": 1, "state": "APPROVED"}})
    args = {"repo": "muai", "number": 7}
    await ok(fake, "pr_review", {**args, "event": "APPROVE"})
    assert _body(fake.requests[0]) == {"event": "APPROVE"}
    await refused(fake, "pr_review", {**args, "event": "REQUEST_CHANGES"})
    assert len(fake.requests) == 1
    tools = connector(fake).tools
    assert "own pull requests" in tools["pr_review"].description
