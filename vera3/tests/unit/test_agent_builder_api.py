"""API конструктора агентов в пульте: только владелец, версии с 409, задания."""
from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from dashboard.app import app
from dashboard.auth import COOKIE_NAME
from dashboard.auth_routes import _set_session_cookie
from starlette.responses import Response
from vera_shared.db import models_agents  # noqa: F401

pytestmark = pytest.mark.asyncio
SAME = {"Sec-Fetch-Site": "same-origin"}
AGENT = {"name": "Триаж", "model": "codex-sub", "app": "vera", "connectors": [{"grant": "vera"}]}
JOB = {"assignment_id": "classify", "prompt": "Вид задачи?",
       "output_schema": {"type": "object", "required": ["kind"]}, "priority": "interactive",
       "deadline_s": 60, "schedule": "on:task_intake"}


def _cookie() -> dict[str, str]:
    resp = Response()
    _set_session_cookie(resp)
    return {COOKIE_NAME: resp.headers["set-cookie"].split(";")[0].split("=", 1)[1]}


@pytest_asyncio.fixture
async def owner(sqlite_db):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://dash", cookies=_cookie()) as c:
        yield c


async def test_stranger_is_refused(sqlite_db):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://dash") as anon:
        assert (await anon.get("/office/agents")).status_code == 401
        assert (await anon.post("/office/agents/triage", headers=SAME,
                                json={**AGENT, "expected_version": 0})).status_code == 401


async def test_owner_builds_an_agent_with_an_assignment(owner):
    r = await owner.post("/office/agents/triage", headers=SAME,
                         json={**AGENT, "expected_version": 0})
    assert r.status_code == 200 and r.json()["agent"]["version"] == 1
    stale = await owner.post("/office/agents/triage", headers=SAME,
                             json={**AGENT, "expected_version": 0})
    assert (stale.status_code, stale.json()["current_version"]) == (409, 1)
    r = await owner.post("/office/agents/triage/assignments", headers=SAME, json=JOB)
    assert r.status_code == 200 and r.json()["assignment"]["version"] == 1
    view = (await owner.get("/office/agents/triage")).json()["agent"]
    assert [a["assignment_id"] for a in view["assignments"]] == ["classify"]
    assert [a["agent_def_id"] for a in
            (await owner.get("/office/agents?app=vera")).json()["agents"]] == ["triage"]
    assert len((await owner.get("/office/agents/triage/history")).json()["history"]) == 1


@pytest.mark.parametrize(("path", "body", "code"), [
    ("/office/agents/triage", AGENT, 422),
    ("/office/agents/triage", {**AGENT, "expected_version": 0, "app": "x"}, 422),
    ("/office/agents/triage", {**AGENT, "expected_version": 0, "connectors": [1]}, 422),
    ("/office/agents/triage", {**AGENT, "expected_version": 0,
                               "connectors": [{"grant": "vera", "token": "x"}]}, 422),
    ("/office/agents/triage", {**AGENT, "expected_version": 0, "active": "yes"}, 422),
    ("/office/agents/triage", {**AGENT, "expected_version": 0, "extra": 1}, 422),
    ("/office/agents/triage", {**AGENT, "expected_version": 0, "active": True}, 422),
    ("/office/agents/ghost/assignments", JOB, 404),
    ("/office/agents/ghost/assignments", {**JOB, "deadline_s": "1"}, 422),
])
async def test_bad_requests(owner, path, body, code):
    assert (await owner.post(path, headers=SAME, json=body)).status_code == code


async def test_unknown_and_invalid_ids(owner):
    assert (await owner.get("/office/agents/ghost")).status_code == 404
    assert (await owner.get("/office/agents/Bad%20Id")).status_code == 422
    r = await owner.post("/office/agents/triage", headers=SAME, content=b"[]")
    assert r.status_code == 422
