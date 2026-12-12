"""API ограничителей: пульт (только владелец, правки same-origin) и MCP office_guard_check."""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from dashboard.app import app
from dashboard.auth import COOKIE_NAME
from dashboard.auth_routes import _set_session_cookie
from starlette.responses import Response
from vera_mcp.office_guard_tool import office_guard_check
from vera_shared.db import models_office_guards  # noqa: F401

pytestmark = pytest.mark.asyncio
SAME = {"Sec-Fetch-Site": "same-origin"}


def _cookie() -> dict[str, str]:
    resp = Response()
    _set_session_cookie(resp)
    return {COOKIE_NAME: resp.headers["set-cookie"].split(";")[0].split("=", 1)[1]}


@pytest_asyncio.fixture
async def owner(sqlite_db):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://dash", cookies=_cookie()) as c:
        yield c


def _ctx(actor: str) -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": actor})))


async def test_stranger_gets_401_and_cross_site_post_403(sqlite_db):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://dash") as anon:
        assert (await anon.get("/office/guards")).status_code == 401
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://dash", cookies=_cookie()) as c:
        r = await c.post("/office/guards/protected_branch",
                         json={"mode": "off", "expected_version": 1, "reason": "x"},
                         headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403


async def test_owner_switches_mode_sees_history_and_rolls_back(owner):
    guards = (await owner.get("/office/guards")).json()["guards"]
    assert {g["mode"] for g in guards} == {"observe"}
    r = await owner.post("/office/guards/protected_branch", headers=SAME,
                         json={"mode": "off", "expected_version": 1, "reason": "неделя"})
    assert r.status_code == 200 and r.json()["guard"]["version"] == 2
    stale = await owner.post("/office/guards/protected_branch", headers=SAME,
                             json={"mode": "off", "expected_version": 1, "reason": "x"})
    assert (stale.status_code, stale.json()["current_version"]) == (409, 2)
    back = await owner.post("/office/guards/protected_branch/rollback", headers=SAME,
                            json={"to_version": 1, "expected_version": 2, "reason": "откат"})
    assert back.json()["guard"]["mode"] == "observe"
    history = (await owner.get("/office/guards/protected_branch/history")).json()["history"]
    assert [h["version"] for h in history] == [3, 2, 1] and history[0]["rollback_of"] == 1
    assert history[0]["changed_by"] == "owner"


@pytest.mark.parametrize(("path", "body", "code"), [
    ("/office/guards/auth", {"mode": "off", "expected_version": 1, "reason": "x"}, 404),
    ("/office/guards/protected_branch", {"mode": "off", "reason": "x"}, 422),
    ("/office/guards/protected_branch", {"mode": "off", "expected_version": True,
                                         "reason": "x"}, 422),
    ("/office/guards/protected_branch", {"mode": "loud", "expected_version": 1,
                                         "reason": "x"}, 422),
    ("/office/guards/protected_branch", {"mode": "enforce", "expected_version": 1,
                                         "reason": "x"}, 422),
    ("/office/guards/protected_branch/rollback", {"to_version": 1}, 422),
])
async def test_bad_changes_are_refused(owner, path, body, code):
    assert (await owner.post(path, headers=SAME, json=body)).status_code == code


async def test_non_json_body_is_refused(owner):
    r = await owner.post("/office/guards/protected_branch", headers=SAME, content=b"[1]")
    assert r.status_code == 422


async def test_mcp_check_journals_and_panel_shows_the_hit(owner):
    got = await office_guard_check("git_push", _ctx("codex"), task_id="t9",
                                   branch="master", force=True)
    assert got == {"allowed": True, "blocked_by": [], "hits": [
        {"guard_key": "protected_branch", "mode": "observe",
         "reason": "force-push to protected branch master"}]}
    hits = (await owner.get("/office/guards/hits?guard_key=protected_branch")).json()["hits"]
    assert [(h["actor"], h["task_id"], h["room"]) for h in hits] == [("codex", "t9", "main")]
    assert (await owner.get("/office/guards/hits?guard_key=nope")).status_code == 404
    assert (await owner.get("/office/guards/nope/history")).status_code == 404


async def test_mcp_as_owner_only_for_owner_voice_principals(sqlite_db, monkeypatch):
    monkeypatch.setenv("OFFICE_OWNER_VOICE_PRINCIPALS", "sim")
    with pytest.raises(PermissionError):
        await office_guard_check("send_message", _ctx("codex"), as_owner=True)
    got = await office_guard_check("send_message", _ctx("sim"), as_owner=True,
                                   trust_class="external")
    assert got["hits"] == []
    with pytest.raises(ValueError, match="invalid_request"):
        await office_guard_check("launch", _ctx("codex"))
    with pytest.raises(ValueError, match="invalid_request"):
        await office_guard_check("deploy", _ctx("sim"), as_owner=True)
