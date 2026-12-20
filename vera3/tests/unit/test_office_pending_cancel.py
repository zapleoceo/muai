"""R3: список отмен виден владельцу, действия доступны в отдельных карточках."""
from __future__ import annotations

import base64
import json
import os

os.environ.setdefault("TOKEN_SECRET", base64.urlsafe_b64encode(b"0" * 32).decode())
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import httpx  # noqa: E402
import pytest  # noqa: E402
from dashboard.app import app  # noqa: E402
from dashboard.auth import COOKIE_NAME  # noqa: E402
from dashboard.auth_routes import _set_session_cookie  # noqa: E402
from dashboard.office_pending_cancel import load_pending  # noqa: E402
from starlette.responses import Response  # noqa: E402
from vera_shared.db.engine import get_session  # noqa: E402
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow  # noqa: E402
from vera_shared.room import tasks  # noqa: E402
from vera_shared.room.owner_task_actions import cancel_by_owner  # noqa: E402

pytestmark = pytest.mark.asyncio
PAGE = "/office/hourly/cancellations"


def _cookie() -> dict[str, str]:
    resp = Response()
    _set_session_cookie(resp)
    return {COOKIE_NAME: resp.headers["set-cookie"].split(";")[0].split("=", 1)[1]}


async def _scope(pending: list[str], message_id: str = "scope-1", body: str | None = None) -> None:
    record = {"pending_owner_cancellations": [{"room": "main", "task_id": t, "source": "room:12"}
                                              for t in pending],
              "excluded_jira_backlog": [], "current_handoffs": []}
    async with get_session() as s:
        s.add(RoomMessageRow(room="main", message_id=message_id, from_agent="dot",
                             to_agent="office-dashboard", task_id=None, status="info",
                             body=body or "OFFICE_SCOPE_V1\n" + json.dumps(record)))


async def _task(task_id: str, title: str = "Задача <b>x</b>") -> None:
    await tasks.claim(room="main", task_id=task_id, agent="codex", lease_seconds=60, title=title)
    await tasks.release(room="main", task_id=task_id, agent="codex", fencing_token=1, status="open")


async def _get(path: str, *, owner: bool = True) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                 cookies=_cookie() if owner else {}) as c:
        return await c.get(path)


async def _status(task_id: str) -> str:
    async with get_session() as s:
        return (await s.get(RoomTaskRow, ("main", task_id))).status


async def test_page_lists_open_pending_cancellations_escaped(sqlite_db):
    await _task("A")
    await _task("B")
    await _scope(["A", "B", "GONE"])
    await cancel_by_owner(room="main", task_id="B", reason="уже закрыта")
    r = await _get(PAGE)
    assert r.status_code == 200 and r.headers["cache-control"] == "private, no-store"
    assert "scope-1" in r.text and "room:12" in r.text and "&lt;b&gt;x" in r.text
    assert "<b>x</b>" not in r.text and "/office/hourly/apply-cancellations" not in r.text
    assert "GONE" not in r.text and "B</a>" not in r.text and "A</a>" in r.text
    assert 'href="/office/hourly/detail/main/A"' in r.text


async def test_page_without_scope_record_says_coverage_unknown(sqlite_db):
    r = await _get(PAGE)
    assert r.status_code == 200 and "не загружена" in r.text and "Отменить все" not in r.text


async def test_bad_newest_record_is_unknown_not_an_older_fallback(sqlite_db):
    await _task("A")
    await _scope(["A"], "old")
    await _scope([], "new", body="OFFICE_SCOPE_V1\n{broken")
    assert await load_pending() == (None, [])


async def test_page_with_nothing_pending(sqlite_db):
    await _scope([])
    r = await _get(PAGE)
    assert "ожидающих записи отмен нет" in r.text and "Отменить все" not in r.text



async def test_view_never_applies_pending_cancellations(sqlite_db):
    await _task("A")
    await _scope(["A"])
    anonymous = await _get(PAGE, owner=False)
    assert anonymous.status_code == 303 and anonymous.headers["location"] == "/login"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                 cookies=_cookie()) as c:
        denied = await c.post("/office/hourly/apply-cancellations",
                              headers={"Sec-Fetch-Site": "same-origin"},
                              data={"revision": "scope-1", "task_id": "A"})
        assert denied.status_code == 404
    assert await _status("A") == "open"


async def test_bookmark_redirect_and_the_page_do_not_collide(monkeypatch, sqlite_db):
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://console.example")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                                 cookies=_cookie()) as c:
        old = await c.get("/office/hourly")
        new = await c.get(PAGE)
    assert old.status_code == 303 and old.headers["location"] == "https://console.example/#summary"
    assert new.status_code == 200
