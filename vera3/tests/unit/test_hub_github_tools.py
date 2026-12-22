"""Инструменты чтения `vera/github`: аккаунт владельца, поиск, обрезка, issues, review, логи CI."""
from __future__ import annotations

import base64
import json

import httpx
import pytest
from hub_github_support import (
    EMAIL,
    MUAI,
    OWNER,
    REPO,
    SHA,
    TOKEN,
    FakeGithub,
    ok,
    refused,
)
from vera_hub.github_api import log_url
from vera_hub.github_shapes import MAX_TEXT, window

STORAGE = "https://productionresultssa7.blob.core.windows.net/logs/1?sig=SIGNATURE"
FOREIGN = {"name": "x", "full_name": "someone/x", "owner": {"login": "someone"}}
NEXT = {"link": '<https://api.github.com/x?page=2>; rel="next"'}


@pytest.mark.asyncio
async def test_repos_list_reads_the_personal_account_not_an_organisation():
    fake = FakeGithub({("GET", "/user/repos"): (200, [MUAI, FOREIGN], NEXT)})
    found = await ok(fake, "repos_list", {"per_page": 2})
    assert [r["full_name"] for r in found["items"]] == ["zapleoceo/muai"]
    assert found["has_more"] is True and EMAIL not in json.dumps(found)
    assert dict(fake.requests[0].url.params) == {"affiliation": "owner", "sort": "updated",
                                                 "per_page": "2", "page": "1"}


@pytest.mark.asyncio
async def test_code_search_stays_inside_the_account():
    hit = {"name": "a.py", "path": "src/a.py", "sha": SHA, "repository": MUAI,
           "text_matches": [{"fragment": "needle"}]}
    fake = FakeGithub({("GET", "/search/code"): {
        "total_count": 2, "incomplete_results": False,
        "items": [hit, {**hit, "path": "foreign.py", "repository": FOREIGN}]}})
    found = await ok(fake, "code_search", {"query": "needle language:python"})
    assert [(x["path"], x["fragments"]) for x in found["items"]] == [("src/a.py", ["needle"])]
    assert fake.requests[0].url.params["q"] == "needle language:python user:zapleoceo"
    await ok(fake, "code_search", {"query": "needle", "repo": "muai"})
    assert fake.requests[1].url.params["q"] == "needle repo:zapleoceo/muai"


def test_window_reads_a_long_text_to_the_end():
    text = "x" * MAX_TEXT + "tail"
    first = window(text, 0, "text")
    assert first["truncated"] is True and len(first["text"]) == MAX_TEXT
    assert window(text, first["next_offset"], "text") == {"text": "tail", "truncated": False}


@pytest.mark.asyncio
async def test_file_read_continues_from_offset_and_names_unreadable_files():
    def file(content: bytes, **extra):
        return {"type": "file", "path": "f", "encoding": "base64",
                "content": base64.b64encode(content).decode(), **extra}

    path = ("GET", f"{REPO}/contents/f")
    args = {"repo": "muai", "path": "f"}
    long = FakeGithub({path: file(b"x" * MAX_TEXT + b"tail")})
    assert (await ok(long, "file_read", args))["next_offset"] == MAX_TEXT
    assert (await ok(long, "file_read", {**args, "offset": MAX_TEXT}))["text"] == "tail"
    for answer, note in ((file(b"\xff\xfe"), "binary"), (file(b"", encoding="none"), "1 MB"),
                         ([], "folder"), ({"type": "symlink"}, "not a file")):
        assert note in (await ok(FakeGithub({path: answer}), "file_read", args))["note"]


@pytest.mark.asyncio
async def test_cut_fields_are_named_and_folders_are_listed_whole():
    files = [{"filename": "big.py", "patch": "+" * 5000}, {"filename": "ok.py", "patch": "+"}]
    fake = FakeGithub({("GET", f"{REPO}/pulls/7/files"): files,
                       ("GET", f"{REPO}/contents/tests"): [{"name": str(i)} for i in range(150)]})
    big, small = (await ok(fake, "pr_files", {"repo": "muai", "number": 7}))["items"]
    assert big["truncated"] == ["patch"] and "truncated" not in small
    folder = await ok(fake, "tree_list", {"repo": "muai", "path": "tests"})
    assert len(folder["items"]) == 150 and folder["truncated"] is False


@pytest.mark.asyncio
async def test_issues_leave_out_pull_requests_and_keep_labels():
    issue = {"number": 1, "title": "Bug", "state": "open", "labels": [{"name": "bug"}],
             "user": {"login": "zapleoceo", "email": EMAIL}, "body": "text"}
    fake = FakeGithub({("GET", f"{REPO}/issues"): [issue, {**issue, "pull_request": {}}],
                       ("GET", f"{REPO}/issues/1"): issue,
                       ("GET", f"{REPO}/issues/1/comments"): [{"id": 5, "body": "c" * 60_000}]})
    found = await ok(fake, "issues_list", {"repo": "muai", "labels": ["bug", "ui"]})
    assert len(found["items"]) == 1 and found["pull_requests_skipped"] == 1
    assert found["items"][0]["labels"] == ["bug"] and EMAIL not in json.dumps(found)
    assert fake.requests[0].url.params["labels"] == "bug,ui"
    assert (await ok(fake, "issue_get", {"repo": "muai", "number": 1}))["is_pull_request"] is False
    comments = await ok(fake, "issue_comments", {"repo": "muai", "number": 1})
    assert len(comments["items"][0]["body"]) == 60_000


@pytest.mark.asyncio
async def test_reviews_line_comments_runs_and_jobs():
    fake = FakeGithub({
        ("GET", f"{REPO}/pulls/7/reviews"): [{"id": 1, "state": "COMMENTED", "user": OWNER}],
        ("GET", f"{REPO}/pulls/7/comments"): [{"id": 2, "path": "a.py", "line": 3, "body": "why"}],
        ("GET", f"{REPO}/actions/workflows"): {"total_count": 1, "workflows": [
            {"id": 4, "path": ".github/workflows/deploy.yml"}]},
        ("GET", f"{REPO}/actions/runs"): {"total_count": 1, "workflow_runs": [{"id": 9}]},
        ("GET", f"{REPO}/actions/runs/9/jobs"): (200, {"total_count": 40, "jobs": [
            {"id": 3, "name": "test", "steps": [{"number": 1, "name": "pytest"}]}]}, NEXT)})
    pr = {"repo": "muai", "number": 7}
    assert (await ok(fake, "pr_reviews", pr))["items"][0]["state"] == "COMMENTED"
    assert (await ok(fake, "pr_review_comments", pr))["items"][0]["line"] == 3
    assert (await ok(fake, "ci_workflows", {"repo": "muai"}))["items"][0]["id"] == 4
    runs = await ok(fake, "ci_runs", {"repo": "muai", "status": "failure", "head_sha": SHA})
    assert runs["items"] == [{"id": 9}] and fake.requests[-1].url.params["head_sha"] == SHA
    jobs = await ok(fake, "ci_jobs", {"repo": "muai", "run_id": 9})
    assert jobs["total"] == 40 and jobs["has_more"] is True
    assert jobs["items"][0]["steps"][0]["name"] == "pytest"


@pytest.mark.asyncio
async def test_unexpected_shape_is_an_error_not_an_empty_answer():
    for name, args in (("repos_list", {}), ("code_search", {"query": "x"}),
                       ("pr_list", {"repo": "muai"}), ("ci_failed_logs", {"repo": "muai",
                                                                         "run_id": 1})):
        assert "unexpected shape" in await refused(FakeGithub(always={"x": 1}), name, args)


@pytest.mark.parametrize("url,good", [
    (STORAGE, True), ("https://pipelines.actions.githubusercontent.com/a", True),
    ("http://productionresultssa7.blob.core.windows.net/a", False),
    ("https://evil.blob.core.windows.net/a", False),
    ("https://productionresultssa7.blob.core.windows.net.evil.com/a", False),
    ("https://productionresultssa7.blob.core.windows.net:8443/a", False),
    ("https://productionresultssa7.blob.core.windows.net@evil.com/a", False),
    ("https://user@productionresultssa7.blob.core.windows.net/a", False),
    ("https://evilactions.githubusercontent.com/a", False),
    ("https://api.github.com/a", False), ("/relative", False), ("", False)])
def test_log_storage_host_is_checked(url, good):
    assert (log_url(url) is not None) is good


def _log_routes(location: str = STORAGE) -> dict:
    return {("GET", f"{REPO}/actions/jobs/3/logs"): (302, None, {"location": location}),
            ("GET", "/logs/1"): lambda _r: httpx.Response(200, text="start" + "." * 2000 + "BOOM")}


@pytest.mark.asyncio
async def test_job_log_goes_to_storage_without_the_token():
    fake = FakeGithub(_log_routes())
    got = await ok(fake, "ci_job_log", {"repo": "muai", "job_id": 3, "tail_bytes": 1000})
    assert got["log"].endswith("BOOM") and len(got["log"]) == 1000
    assert got["truncated"] is True and got["total_bytes"] == 2009
    api, storage = fake.requests
    assert api.headers["authorization"] == f"Bearer {TOKEN}"
    assert storage.url.host == "productionresultssa7.blob.core.windows.net"
    assert "authorization" not in storage.headers and TOKEN not in str(storage.headers)
    assert "SIGNATURE" not in json.dumps(got)
    whole = await ok(fake, "ci_job_log", {"repo": "muai", "job_id": 3})
    assert whole["truncated"] is False and whole["log"].startswith("start")


@pytest.mark.asyncio
async def test_job_log_refuses_a_foreign_host_and_a_second_redirect(monkeypatch):
    args = {"repo": "muai", "job_id": 3}
    foreign = FakeGithub(_log_routes("https://evil.example/logs/1"))
    text = await refused(foreign, "ci_job_log", args)
    assert "unknown log storage" in text and "evil" not in text and len(foreign.requests) == 1
    again = FakeGithub(_log_routes() | {("GET", "/logs/1"): (302, None, {"location": STORAGE})})
    assert "refused the log" in await refused(again, "ci_job_log", args)
    assert len(again.requests) == 2
    monkeypatch.setattr("vera_hub.github_api.MAX_LOG", 100)
    assert "too large" in await refused(FakeGithub(_log_routes()), "ci_job_log", args)


@pytest.mark.asyncio
async def test_failed_logs_cover_failed_jobs_and_survive_an_expired_one():
    jobs = [{"id": 2, "name": "lint", "conclusion": "success"},
            {"id": 3, "name": "test", "conclusion": "failure"},
            *({"id": 10 + i, "name": f"j{i}", "conclusion": "timed_out"} for i in range(5))]
    fake = FakeGithub(_log_routes() | {
        ("GET", f"{REPO}/actions/runs/9/jobs"): {"jobs": jobs},
        ("GET", f"{REPO}/actions/jobs/10/logs"): (410, {"message": "Gone"}),
        ("GET", f"{REPO}/actions/jobs/11/logs"): (403, {"message": "no"})})
    got = await ok(fake, "ci_failed_logs", {"repo": "muai", "run_id": 9})
    assert got["failed_jobs"] == 6 and len(got["items"]) == 5
    assert got["items"][0]["name"] == "test" and got["items"][0]["log"].endswith("BOOM")
    assert got["items"][1]["log"] is None and got["items"][1]["status"] == 410
    assert "Actions: read" in got["items"][2]["error"]
    assert got["not_shown"] == [{"id": 14, "name": "j4"}]
    assert ("GET", f"{REPO}/actions/jobs/2/logs") not in fake.sent()
