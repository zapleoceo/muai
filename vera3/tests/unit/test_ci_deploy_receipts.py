"""Reject partial GitHub evidence even when individual steps are green."""
from __future__ import annotations

import httpx
import pytest
from vera_shared.office.mail_intake import ci_github, ci_resolve

pytestmark = pytest.mark.asyncio
REPO = "zapleoceo/aibroker"
HEAD, MERGE = "a" * 40, "b" * 40


async def test_extra_configuration_cannot_replace_the_server_receipt(monkeypatch):
    monkeypatch.setenv(ci_resolve.RECEIPTS_ENV, '{"zapleoceo/SIM": ["ci.yml", "build", "checkout"]}')
    assert ci_resolve.receipts()[ci_resolve.SIM] == (".github/workflows/ci.yml", "Deploy production", "Readiness smoke")


@pytest.mark.parametrize("result", ["cancelled", "failure", None])
async def test_newer_sim_deploy_rules_out_an_older_success(result):
    def runs(request):
        assert "status" not in request.url.params
        run = {"event": "push", "run_attempt": 1, "status": "completed" if result else "in_progress"}
        return httpx.Response(200, json={"workflow_runs": [
            {**run, "id": 3, "conclusion": result}, {**run, "id": 2, "conclusion": "success"},
        ]})

    async with ci_github.client(httpx.MockTransport(runs)) as http:
        assert await ci_resolve._green(http, ci_resolve.SIM, 7, "main", (1, 1), [(311, MERGE, 1)]) is None


@pytest.mark.parametrize("change,total", [
    ({}, 1), ({"run_id": 2}, 1), ({"run_attempt": 1}, 1), ({"head_sha": MERGE}, 1), ({}, 2), ({}, None),
])
async def test_job_belongs_to_this_attempt(change, total):
    run = {"id": 1, "run_attempt": 2, "head_sha": HEAD, "path": ".github/workflows/deploy.yml"}
    job = {"name": "deploy", "run_id": 1, "run_attempt": 2, "head_sha": HEAD, "conclusion": "success",
           "steps": [{"name": "Trigger restricted deploy", "conclusion": "success"}], **change}

    def answer(request):
        if "/compare/" in request.url.path:
            return httpx.Response(200, json={"status": "ahead"})
        return httpx.Response(200, json={"total_count": total, "jobs": [job]})

    transport = httpx.MockTransport(answer)
    async with ci_github.client(transport) as http:
        assert await ci_resolve._deployed(http, REPO, run) == (not change and total == 1)


@pytest.mark.parametrize("count,available", [(0, 0), (None, 1), (1, 0), (2, 1), (101, 100), (101, 101),
                                              (3000, 3000), (3001, 3000)])
async def test_paginated_files_must_be_complete(count, available):
    def files(request):
        start = 100 * (int(request.url.params["page"]) - 1)
        return httpx.Response(200, json=[{"filename": str(i)} for i in range(start, min(start + 100, available))])

    async with ci_github.client(httpx.MockTransport(files)) as http:
        paths = await ci_resolve._changed(http, REPO, 370, count)
        assert (paths is not None) == (count == available and available > 0)


@pytest.mark.parametrize("entries", [
    [{"filename": "a"}, {"filename": "a"}], [{"filename": "a", "status": "renamed"}], [{}],
])
async def test_invalid_or_duplicate_paths_are_not_proof(entries):
    async with ci_github.client(httpx.MockTransport(lambda _: httpx.Response(200, json=entries))) as http:
        assert await ci_resolve._changed(http, REPO, 370, len(entries)) is None


@pytest.mark.parametrize("kind,mode,oid,expected", [
    ("blob", "100644", HEAD, True), ("blob", "100755", HEAD, False), ("blob", "120000", HEAD, False),
    ("commit", "160000", HEAD, False), ("commit", "160000", MERGE, False),
])
async def test_tree_identity_includes_mode_and_kind(kind, mode, oid, expected):
    def server(request):
        path = request.url.path
        if path.endswith("/files"):
            return httpx.Response(200, json=[{"filename": "service"}])
        if "/compare/" in path:
            return httpx.Response(200, json={"status": "ahead"})
        entry = {"path": "service", "type": kind, "mode": mode, "sha": oid}
        if path.endswith(MERGE):
            entry.update(type="blob", mode="100644", sha=HEAD)
            if kind == "commit" and oid == MERGE:
                entry.update(type="commit", mode="160000")
        return httpx.Response(200, json={"truncated": False, "tree": [entry]})

    async with ci_github.client(httpx.MockTransport(server)) as http:
        tree = await ci_resolve._tree(http, REPO, HEAD)
        assert await ci_resolve._carries(http, REPO, 370, MERGE, 1, HEAD, tree) is expected


async def test_sim_extra_text_after_correct_receipt_is_not_a_proof():
    stamp = "2026-12-28T16:07:30Z "
    log = (f"{stamp}##[group]Run SSH\ncat /var/www/sim/REVISION\n##[endgroup]\n"
           f"{stamp}{HEAD}\n{stamp}other {HEAD}\n{stamp}##[group]Run cleanup\n")
    step = {"started_at": stamp.strip(), "completed_at": stamp.strip()}
    async with ci_github.client(httpx.MockTransport(lambda _: httpx.Response(200, text=log))) as http:
        assert not await ci_resolve._sim_revision(http, {"id": 931, "head_sha": HEAD}, step, HEAD)
