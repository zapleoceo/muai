"""Сторож карточек: статус PR из публичного GitHub — без токена, с бюджетом и кешем."""
from __future__ import annotations

import httpx
import pytest
from vera_shared.office.janitor.github import PrStatusCache, pr_statuses
from vera_shared.office.janitor.prs import PrRef

pytestmark = pytest.mark.asyncio
PR = PrRef("zapleoceo/muai", 141)
SHA = "b2c82243" * 5


def github(*, merged: bool = True, deploy: str = "success", status: int = 200):
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert "authorization" not in request.headers
        if status != 200:
            return httpx.Response(status, json={"message": "rate limit"})
        path = request.url.path
        if path.endswith("/pulls/141"):
            return httpx.Response(200, json={"merged": merged, "merge_commit_sha": SHA})
        if path.endswith("/actions/runs"):
            assert request.url.params["head_sha"] == SHA
            return httpx.Response(200, json={"workflow_runs": [
                {"id": 7, "conclusion": "success", "html_url": "https://gh/runs/7"}]})
        if path.endswith("/runs/7/jobs"):
            return httpx.Response(200, json={"jobs": [
                {"name": "test", "conclusion": "success"},
                {"name": "deploy", "conclusion": deploy}]})
        return httpx.Response(404)

    return httpx.MockTransport(handle), calls


async def test_merged_with_successful_deploy_job_is_deployed_and_cached_for_good():
    transport, calls = github()
    cache = PrStatusCache()
    st = (await pr_statuses([PR], cache=cache, transport=transport))[PR]
    assert (st.merged, st.deployed, st.merge_sha, st.deploy_run_url) == (
        True, True, SHA, "https://gh/runs/7")
    assert len(calls) == 3
    again = await pr_statuses([PR], cache=cache, transport=transport)
    assert again[PR] == st and len(calls) == 3


@pytest.mark.parametrize("deploy", ["skipped", "failure"])
async def test_merged_without_successful_deploy_is_not_deployed(deploy):
    transport, _ = github(deploy=deploy)
    st = (await pr_statuses([PR], cache=PrStatusCache(), transport=transport))[PR]
    assert (st.merged, st.deployed) == (True, False)


async def test_open_pr_is_neither_and_asks_once():
    transport, calls = github(merged=False)
    st = (await pr_statuses([PR], cache=PrStatusCache(), transport=transport))[PR]
    assert (st.merged, st.deployed) == (False, False) and len(calls) == 1


async def test_rate_limit_leaves_status_unknown_and_stops_the_pass():
    transport, calls = github(status=403)
    other = PrRef("zapleoceo/sim", 293)
    out = await pr_statuses([PR, other], cache=PrStatusCache(), transport=transport)
    assert out == {PR: None, other: None} and len(calls) == 1


async def test_call_budget_caps_one_pass():
    transport, calls = github()
    refs = [PrRef("zapleoceo/muai", 141), PrRef("zapleoceo/muai", 142)]
    out = await pr_statuses(refs, calls=2, cache=PrStatusCache(), transport=transport)
    assert out[refs[0]] is None and out[refs[1]] is None and len(calls) == 2
