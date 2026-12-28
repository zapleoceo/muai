"""Only a verified merge tree and an unambiguous first CI attempt can support old QA records."""
from unittest.mock import AsyncMock, Mock

import pytest
from dashboard.console import github_facts as facts

HEAD, MERGE, TREE, TIP, BASE = (char * 40 for char in "abcde")
PR = 1175
REPO = {"full_name": "zapleoceo/muai"}
LINK = {"number": PR, "head": {"sha": HEAD}}
CI = {"event": "pull_request", "head_sha": HEAD, "path": ".github/workflows/deploy.yml",
      "repository": REPO, "head_repository": REPO, "pull_requests": [LINK], "id": 41,
      "status": "completed", "conclusion": "success", "run_number": 15, "run_attempt": 1}
pytestmark = pytest.mark.asyncio


async def snapshot(monkeypatch, *, runs=None, base=None, pull=None, deploy="success"):
    pr = {"merged": True, "landing": "", "draft": False, "state": "closed", "number": PR,
          "merge_commit_sha": MERGE, "head": {"repo": REPO, "sha": HEAD},
          "base": {"repo": REPO, "sha": BASE, "ref": "master"}, **(pull or {})}
    comparison = {"behind_by": 0, "base_commit": {"sha": MERGE, "commit": {"tree": {"sha": TREE}}}}
    if base is not None:
        comparison["base_commit"] = base
    responses = {
        "branches/master": {"commit": {"sha": TIP}},
        f"compare/{MERGE}...{TIP}": comparison,
        "actions/workflows/deploy.yml/runs": {"workflow_runs": [{
            **CI, "event": "push", "head_branch": "master", "head_sha": TIP, "id": 55, "run_attempt": 3,
        }]},
    }
    seen = []

    async def get(path, params=None):
        seen.append(path)
        return Mock(json=Mock(return_value=responses[path.removeprefix("/repos/zapleoceo/muai/")]))

    monkeypatch.setattr(facts.github, "_get", get)
    monkeypatch.setattr(facts.github, "pull", AsyncMock(return_value=pr))
    monkeypatch.setattr(facts.github, "runs_of", AsyncMock(return_value=[CI] if runs is None else runs))
    monkeypatch.setattr(facts.github, "jobs_of", AsyncMock(return_value=[{"name": "deploy", "conclusion": deploy}]))
    monkeypatch.setattr(facts, "_reviews", AsyncMock(return_value="pass"))
    result = await facts.read("muai", PR)
    assert len(seen) <= 3
    return result


async def test_release_batch_uses_landed_tree_without_extra_get(monkeypatch):
    row = await snapshot(monkeypatch)
    assert (row["sha"], row["tip"], row["landed_tree"]) == (HEAD, TIP, TREE)
    assert (row["ci_run"], row["ci_attempt"], row["deploy_run"]) == (41, 1, 55)
    assert "tested_tree" not in row and "tree" not in row


@pytest.mark.parametrize("override", [
    {"run_attempt": None}, {"run_attempt": True}, {"run_attempt": "1"}, {"run_attempt": 2},
    {"status": "in_progress"}, {"conclusion": "failure"}, {"repository": {"full_name": "other/muai"}},
    {"pull_requests": []}, {"pull_requests": [LINK, LINK]}, {"pull_requests": [None]},
    {"pull_requests": [{**LINK, "number": PR + 1}]}, {"pull_requests": [{**LINK, "head": {"sha": TIP}}]},
])
async def test_never_fall_back_to_an_older_run(monkeypatch, override):
    newer = {**CI, "id": 42, "run_number": 16, **override}
    row = await snapshot(monkeypatch, runs=[newer, CI])
    assert row["ci_run"] == 42 and row["release"] == "deployed"
    assert "ci_attempt" not in row and "landed_tree" not in row


@pytest.mark.parametrize("args", [
    {"runs": []}, {"runs": [{**CI, "head_sha": TIP}]}, {"runs": [{**CI, "head_repository": {}}]},
    {"runs": [{k: v for k, v in CI.items() if k != "run_attempt"}]},
    {"pull": {"landing": "reverted"}}, {"pull": {"base": {"ref": "other"}}},
    {"pull": {"head": {"sha": HEAD, "repo": {"full_name": "fork/muai"}}}}, {"deploy": "skipped"},
    {"base": {}}, {"base": {"sha": TIP, "commit": {"tree": {"sha": TREE}}}},
    {"base": {"sha": MERGE, "commit": None}}, {"base": {"sha": MERGE, "commit": {"tree": {"sha": "x" * 40}}}},
])
async def test_missing_proof_does_not_break_status_collection(monkeypatch, args):
    row = await snapshot(monkeypatch, **args)
    assert row["sha"] == HEAD and row["state"] == "merged" and row["review"] == "pass"
    assert "ci_attempt" not in row and "landed_tree" not in row
