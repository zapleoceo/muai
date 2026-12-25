"""Доступ к источникам только за сессией. Проверки без внешних запросов."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from console_kit import BASE, client, console_app
from dashboard import auth, source_actions
from dashboard.console import agent_connectors, connectors, connectors_repo
from dashboard.console.inbox import sources
from dashboard.console.studio_team.sources import inputs
from dashboard.source_registry import BY_KEY, resolve_source
from dashboard.source_state import can_disconnect
from sqlalchemy import select
from vera_shared.db.models_sources import (
    GmailAccountRow,
    SlackAuthRow,
    TelegramSessionRow,
)

pytestmark = pytest.mark.asyncio
PATH = "/console/api/connectors"
STOP = PATH + "/gmail/disconnect"
CONFIRM = {"confirmed": True, "active": 1}
PRIVATE = "fixture-private"
MAILBOX = "owner.mailbox@example.test"  # the owner sees the whole address, never the token or the error


async def _rows(c):
    response = await c.get(PATH)
    assert response.status_code == 200 and PRIVATE not in response.text
    return {row["key"]: row for row in response.json()}


async def test_registry_and_access(sqlite_db, monkeypatch):
    app = console_app()
    app.include_router(source_actions.router)
    monkeypatch.delenv("TELEGRAM_API_ID", raising=False)
    monkeypatch.setattr(connectors, "gmail_oauth_configured", lambda: False)
    async with client(app, signed_in=False) as c:
        assert (await c.get(PATH)).status_code == 401
        assert (await c.post(STOP, json=CONFIRM)).status_code == 401
    async with client(app) as c:
        rows = await _rows(c)
        assert set(rows) == {"slack", "gmail", "telegram", "whatsapp", "zalo", "listener"}
        assert rows["whatsapp"]["state"] == "new" and rows["zalo"]["state"] == "new"
        assert rows["zalo"]["personal"] == "unsupported" and not rows["zalo"]["stored"]
        assert all(not rows[key].get("connect") for key in ("gmail", "telegram", "whatsapp", "zalo"))
        assert (await c.get("/sources/trello/connect")).status_code == 404
        assert "/login" in (await c.get("/sources/telegram/connect")).text
        monkeypatch.setenv("TELEGRAM_API_ID", "123")
        monkeypatch.setenv("TELEGRAM_API_HASH", PRIVATE)
        monkeypatch.setenv("DASHBOARD_BASE_URL", "https://dashboard.invalid/")
        monkeypatch.setattr(connectors, "gmail_oauth_configured", lambda: True)
        c.cookies.set(auth.COOKIE_NAME, auth.issue_session()[0])
        rows = await _rows(c)
        for key in ("slack", "gmail", "telegram"):
            assert rows[key]["state"] == "new" and not rows[key]["disconnect"]
            assert rows[key]["connect"] == f"https://dashboard.invalid/sources/{key}/connect"
            response = await c.get(f"/sources/{key}/connect")
            assert response.status_code == 303 and response.headers["location"] == f"/api/{key}/start"


async def test_no_identifiers_or_errors_and_partial_reauth(sqlite_db):
    async with sqlite_db() as s:
        s.add_all([
            GmailAccountRow(email=MAILBOX, refresh_token_enc=PRIVATE, needs_reauth=True, last_error=PRIVATE),
            GmailAccountRow(email="second", refresh_token_enc=PRIVATE),
            SlackAuthRow(team_id=PRIVATE, token_enc=PRIVATE, username=PRIVATE, last_error=PRIVATE, is_active=False),
            TelegramSessionRow(phone=PRIVATE, session_string_enc=PRIVATE),
        ])
    async with client(console_app()) as c:
        rows = await _rows(c)
        assert rows["gmail"]["state"] == "partial" and rows["gmail"]["usable"] == 1
        assert rows["gmail"]["active"] == 2 and rows["gmail"]["disconnect"]
        assert [box["name"] for box in rows["gmail"]["mailboxes"]] == [MAILBOX, "second"]
        assert rows["slack"]["state"] == "expired"
        assert all(rows[key]["state"] == "connected" for key in ("telegram",))
        for text in (str(await inputs()), str(await sources.tiles({}, {}))):
            assert PRIVATE not in text and MAILBOX not in text


async def test_confirm_scope_and_history(sqlite_db, monkeypatch):
    monkeypatch.setenv("CONSOLE_BASE_URL", BASE)
    async with sqlite_db() as s:
        s.add(GmailAccountRow(email=MAILBOX, refresh_token_enc=PRIVATE, needs_reauth=True))
    async with client(console_app()) as c:
        assert (await c.post(STOP, headers={"origin": "https://another.invalid"}, json=CONFIRM)).status_code == 403
        assert (await c.post(STOP, json={})).status_code == 422
        assert (await c.post(STOP, json={**CONFIRM, "confirmed": False})).status_code == 400
        assert (await c.post(STOP, json={**CONFIRM, "active": 2})).status_code == 409
        assert (await _rows(c))["gmail"]["state"] == "expired"
        assert (await c.post(STOP, json=CONFIRM)).json() == {"stopped": 1}
        assert (await _rows(c))["gmail"]["state"] == "inactive"
        assert (await c.post(STOP, json=CONFIRM)).status_code == 409
    async with sqlite_db() as s:
        row = (await s.scalars(select(GmailAccountRow))).one()
        assert not row.is_active and row.refresh_token_enc == PRIVATE


async def test_signal_and_failure_isolation(sqlite_db, monkeypatch):
    data = {"state": "pairing", "updated_at": datetime.now(UTC).isoformat()}

    async def signal(*_args):
        return data

    original = connectors_repo.catalog_summary

    async def broken(db, key):
        if key == "slack":
            raise RuntimeError(PRIVATE)
        return await original(db, key)

    monkeypatch.setattr(sources.st, "find", signal)
    monkeypatch.setattr(connectors_repo, "catalog_summary", broken)
    async with client(console_app()) as c:
        rows = await _rows(c)
        assert rows["slack"]["state"] == "unknown" and not rows["slack"]["connect"]
        assert rows["whatsapp"]["state"] == "pairing"
        assert rows["whatsapp"]["last_seen"] == data["updated_at"]
        assert (await sources.whatsapp_state())[0] is False
        data["state"] = "connected"
        assert (await sources.whatsapp_state())[0] is True
        data["updated_at"] = (datetime.now(UTC) - timedelta(minutes=6)).isoformat()
        assert (await _rows(c))["whatsapp"]["state"] == "stale"
        assert (await sources.whatsapp_state())[0] is None
        data.clear()
        data["state"] = "error"
        assert (await _rows(c))["whatsapp"]["state"] == "unknown"
        assert (await sources.whatsapp_state())[0] is None


async def test_removed_sources_keep_names_for_history_only():
    """Приём Instagram и Trello удалён: подключать нечего, а старые события подписаны по-прежнему."""
    for key, title in (("instagram", "Instagram"), ("trello", "Trello")):
        source = resolve_source(key)
        assert key not in BY_KEY and source.connect_url is None
        assert (source.title, source.icon != "•") == (title, True)
        assert not can_disconnect(key) and key not in agent_connectors._SOURCES
