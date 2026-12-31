"""Раздел «Вера» пульта (R2): только владелец, старые экраны живы, без секретов, пустые данные."""
from __future__ import annotations

import logging
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from console_kit import client, console_app
from dashboard.auth import COOKIE_NAME
from dashboard.console.vera.gate import PREFIX
from dashboard.console.vera.routes import ROUTERS
from dashboard.events_service import EventsPage
from fastapi.routing import APIRoute
from hub_support import HUB_KEY, SECRET
from starlette.responses import Response
from vera_shared.redact_view import MASK

pytestmark = pytest.mark.asyncio
FOREIGN = {"origin": "https://other.invalid"}
TOKEN = "".join(["xo", "xb-", "1234567890-", "abcdefghijklmnop"])
NOW = datetime(2026, 12, 19, 10, 0)


def _vera_routes() -> list[APIRoute]:
    return [r for router in ROUTERS for r in router.routes if isinstance(r, APIRoute)]


def _flat(routes):
    for route in routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _flat(inner.routes)
        elif isinstance(route, APIRoute):
            yield route


def _concrete(path: str) -> str:
    return path.replace("{event_id}", "1").replace("{entity_id}", "1")


def _owner_cookie() -> dict[str, str]:
    from dashboard.auth_routes import _set_session_cookie
    response = Response()
    _set_session_cookie(response)
    return {COOKIE_NAME: response.headers["set-cookie"].split(";")[0].split("=", 1)[1]}


@pytest.fixture
def hub_key(monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)


# --- 1. owner-only -----------------------------------------------------------------------------

async def test_owner_only_every_vera_route_refuses_anonymous_and_foreign_origin(sqlite_db):
    routes = _vera_routes()
    assert len(routes) >= 30  # весь раздел на месте: тест не проходит «вхолостую»
    owner_routes = {(method, r.path) for r in routes if r.path.startswith("/console/threads/") for method in r.methods}
    assert owner_routes == {
        ("GET", "/console/threads/status"), ("GET", "/console/threads/callback"),
        ("POST", "/console/threads/secret"), ("POST", "/console/threads/connect"),
        ("POST", "/console/threads/probe"),
    }
    mounted = {(method, r.path) for r in _flat(console_app().routes)
               if r.path.startswith("/console/threads/") for method in r.methods}
    assert mounted == owner_routes | {
        ("POST", "/console/threads/deauthorize"), ("POST", "/console/threads/delete"),
        ("GET", "/console/threads/delete"),
    }
    async with client(console_app(), signed_in=False) as anonymous:
        for route in routes:
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                reply = await anonymous.request(method, _concrete(route.path), json={})
                assert reply.status_code == 401, (method, route.path)
    async with client(console_app()) as owner:
        for route in routes:
            for method in sorted(route.methods & {"POST", "PUT", "PATCH", "DELETE"}):
                reply = await owner.request(method, _concrete(route.path), json={}, headers=FOREIGN)
                assert reply.status_code == 403, (method, route.path)


async def test_owner_only_dashboard_cookie_is_not_enough(sqlite_db):
    """Вход старого дашборда не открывает раздел: нужна сессия пульта."""
    transport = httpx.ASGITransport(app=console_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver",
                                 cookies=_owner_cookie()) as old_login:
        assert (await old_login.get(f"{PREFIX}/approvals")).status_code == 401


# --- 2. старые экраны ----------------------------------------------------------------------------


async def test_desk_keeps_every_old_section_and_redirect():
    from pathlib import Path

    import dashboard.console.pages as pages
    apps = (pages.STATIC_DIR / "js" / "apps.js").read_text(encoding="utf-8")
    for key in ("sources", "processing", "hub", "hublog", "connected", "inbox", "tasks", "connectors"):
        assert f'"{key}"' in apps, key
    from dashboard.console.legacy_pages import _destination
    assert _destination("/hub") == "hub" and _destination("/sources") == "connectors"
    assert _destination("/tasks") == "tasks" and _destination("/events/7") == "event:7"
    assert Path(pages.STATIC_DIR / "js" / "views" / "vera.js").is_file()


# --- 3. без секретов -------------------------------------------------------------------------------

async def test_no_secrets_in_hub_admin_list_and_token_is_shown_once(hub_key, sqlite_db):
    async with client(console_app()) as owner:
        body = {"project": "aib", "slug": "video", "title": "Видео", "transport": "http",
                "url": f"https://aib.example/mcp?token={SECRET}", "auth_kind": "bearer",
                "secret": SECRET}
        assert (await owner.post(f"{PREFIX}/hub/upstream", json=body)).status_code == 200
        created = await owner.post(f"{PREFIX}/hub/agent", json={"name": "duet", "allow": ["aib/video"]})
        assert created.status_code == 200 and created.headers["cache-control"] == "no-store"
        token = created.json()["token"]
        listing = await owner.get(f"{PREFIX}/hub/admin")
        assert token not in listing.text and SECRET not in listing.text
        upstream = listing.json()["upstreams"][0]
        assert upstream["has_secret"] is True and "secret_enc" not in upstream and "token" not in upstream["url"]
        assert upstream["url"] == "https://aib.example/mcp"
        agent = listing.json()["agents"][0]
        assert agent["token_prefix"] == token[:9] and "token_hash" not in agent
        # правка с тем же экранным адресом не теряет адрес с параметрами и секрет
        edit = {**body, "id": upstream["id"], "url": upstream["url"], "secret": ""}
        assert (await owner.post(f"{PREFIX}/hub/upstream", json=edit)).status_code == 200
        from vera_shared.hub.repo_upstreams import list_upstreams
        stored = (await list_upstreams())[0]
        assert SECRET in stored.url and stored.secret_enc
        rotated = await owner.post(f"{PREFIX}/hub/agent/rotate", json={"id": agent["id"]})
        assert rotated.json()["token"] != token and rotated.headers["cache-control"] == "no-store"
        keyed = {"id": agent["id"], "request_id": "a" * 32}
        first, again = [await owner.post(f"{PREFIX}/hub/agent/rotate", json=keyed) for _ in range(2)]
        other = await owner.post(f"{PREFIX}/hub/agent/rotate", json={**keyed, "request_id": "b" * 32})
        assert first.json()["token"] == again.json()["token"] != other.json()["token"]
        from vera_shared.hub import access_log
        assert sum(row.tool == "token" for row in await access_log.recent(20)) == 3  # повтор не записан


async def test_meta_ads_form_reports_invalid_slug_before_discovery(hub_key, sqlite_db):
    from vera_shared.hub.repo_upstreams import list_upstreams

    body = {"project": "personal", "slug": "meta_ads", "url": "https://mcp.facebook.com/ads",
            "auth_kind": "oauth"}
    async with client(console_app()) as owner:
        refused = await owner.post(f"{PREFIX}/hub/upstream", json=body)
        assert refused.status_code == 422 and "Короткое имя" in refused.json()["detail"]
        assert not await list_upstreams()
        saved = await owner.post(f"{PREFIX}/hub/upstream", json={**body, "slug": "metaads"})
        assert saved.status_code == 200
    [upstream] = await list_upstreams()
    assert upstream.slug == "metaads" and upstream.auth_kind == "oauth"
    assert not upstream.secret_enc


async def test_new_key_always_wins_and_only_forget_erases_it(hub_key, sqlite_db):
    from vera_shared.hub.repo_upstreams import list_upstreams
    from vera_shared.hub.secrets import unseal

    async def key() -> str | None:
        sealed = (await list_upstreams())[0].secret_enc
        return unseal(sealed) if sealed else None

    path = f"{PREFIX}/hub/upstream"
    async with client(console_app()) as owner:
        body = {"project": "aib", "slug": "video", "url": "https://aib.example/mcp", "auth_kind": "bearer",
                "secret": "old-key"}
        assert (await owner.post(path, json=body)).status_code == 200
        body["id"] = (await list_upstreams())[0].id
        assert (await owner.post(path, json={**body, "secret": "new-key"})).status_code == 200
        assert await key() == "new-key"
        # страница, открытая до обновления, ещё шлёт галочку: ключ не теряется
        assert (await owner.post(path, json={**body, "clear_secret": True})).status_code == 422
        for kind in ("none", "oauth"):
            refused = await owner.post(path, json={**body, "secret": "typed", "auth_kind": kind})
            assert refused.status_code == 422 and "ключ" in refused.json()["detail"]
        assert await key() == "new-key"
        assert (await owner.post(f"{path}/forget", json={"id": body["id"]})).status_code == 200
        assert await key() is None and (await list_upstreams())[0].url == body["url"]
        assert (await owner.post(f"{path}/forget", json={"id": 999})).status_code == 404


async def test_personal_hub_switch_keeps_credentials_and_hides_retired_rows(hub_key, sqlite_db):
    from vera_shared.hub.repo_upstreams import list_upstreams, set_health

    bodies = [
        {"project": "aib", "slug": "video", "title": "Видео",
         "url": f"https://aib.example/mcp?token={SECRET}", "auth_kind": "bearer", "secret": SECRET},
        {"project": "stepan", "slug": "stepan", "title": "Степан 2", "url": "https://archive.example/mcp"},
        {"project": "itstep", "slug": "crm", "title": "IT STEP CRM", "url": "https://crm.example/mcp"},
        {"project": "itstep", "slug": "atlassian", "title": "Atlassian", "url": "https://jira.example/mcp"},
    ]
    async with client(console_app()) as owner:
        for body in bodies:
            assert (await owner.post(f"{PREFIX}/hub/upstream", json=body)).status_code == 200
        stored = next(u for u in await list_upstreams() if u.slug == "video")
        await set_health(stored.id, "ok")
        toggle = f"{PREFIX}/hub/upstream/enabled"
        target = {"project": "aib", "slug": "video"}
        assert (await owner.post(toggle, json={**target, "enabled": False})).status_code == 200
        fresh = next(u for u in await list_upstreams() if u.id == stored.id)
        assert not fresh.enabled and fresh.health == "unknown" and fresh.health_at is None
        assert (fresh.secret_enc, fresh.url) == (stored.secret_enc, stored.url)
        assert (await owner.post(toggle, json={**target, "enabled": True})).status_code == 200
        assert (await owner.post(toggle, json={"project": "itstep", "slug": "crm", "enabled": False})).status_code == 404
        listing = await owner.get(f"{PREFIX}/hub/admin")
        assert SECRET not in listing.text
        rows = {x["slug"]: x for x in listing.json()["upstreams"]}
        assert rows["video"]["enabled"] and rows["video"]["state"] == "pending"
        assert rows["atlassian"]["personal_hub"] and rows["video"]["personal_hub"]
        assert all(rows[key]["enabled"] and not rows[key]["personal_hub"] for key in ("stepan", "crm"))


async def test_no_secrets_in_approvals_events_search_and_slack(sqlite_db, caplog, monkeypatch):
    secret_line = f"ключ api_key={TOKEN} и пароль"
    proposal = SimpleNamespace(id=3, tool="hide_event", client="duet", created_at=NOW, target_id="9",
                               args={"reason": secret_line}, after={"preview": {"excerpt": secret_line}})
    memory = SimpleNamespace(id=4, content_text=secret_line, occurred_at=NOW)
    row = {"id": 1, "source": "gmail", "triage_status": "done", "importance": 5, "occurred_at": NOW,
           "content_text": f"From: A <a@x.example>\nSubject: s\n---\n{secret_line}", "metadata": {},
           "account": "me", "project": None, "content_extra": None, "triage_error": None}
    page = EventsPage(rows=[row], has_more=False, timed_out=False)
    answer = httpx.Response(200, json={"answer": secret_line, "results": [], "provider": "p", "cost_usd": 0.1})

    class FakeClient:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k): return answer

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr("dashboard.console.vera.search._client", FakeClient)
    monkeypatch.setattr("dashboard.console.vera.connect.verify", AsyncMock(return_value=({"team": "T", "user": "U"}, None)))
    saved = AsyncMock()
    monkeypatch.setattr("dashboard.console.vera.connect.save_token", saved)
    async with client(console_app()) as owner:
        with patch("dashboard.console.vera.approvals.proposals.pending", AsyncMock(return_value=[proposal])), \
                patch("dashboard.console.vera.approvals.agent_memory.pending_agent_memories",
                      AsyncMock(return_value=[memory])):
            texts = (await owner.get(f"{PREFIX}/approvals")).text
        with patch("dashboard.console.vera.events.load_events_page", AsyncMock(return_value=page)), \
                patch("dashboard.console.vera.events.get_event_sources", AsyncMock(return_value=[])):
            texts += (await owner.get(f"{PREFIX}/events")).text
        with patch("dashboard.console.vera.events.load_event_card", AsyncMock(return_value=(row, {}))):
            texts += (await owner.get(f"{PREFIX}/events/1")).text
        texts += (await owner.post(f"{PREFIX}/search", json={"q": "что с ключом"})).text
        connected = await owner.post(f"{PREFIX}/connect/slack", json={"token": TOKEN})
    assert connected.status_code == 200 and TOKEN not in connected.text
    saved.assert_awaited_once()
    assert TOKEN not in texts and MASK in texts
    assert TOKEN not in caplog.text


# --- 4. пустые и недоступные данные ---------------------------------------------------------------

async def test_missing_data_empty_database_gives_empty_screens_not_errors(sqlite_db):
    empty_page = EventsPage(rows=[], has_more=False, timed_out=False)
    async with client(console_app()) as owner:
        with patch("dashboard.console.vera.events.load_events_page", AsyncMock(return_value=empty_page)), \
                patch("dashboard.console.vera.events.get_event_sources", AsyncMock(side_effect=OSError("down"))):
            events = await owner.get(f"{PREFIX}/events")
        assert events.status_code == 200
        assert events.json()["items"] == [] and events.json()["sources"] == []
        with patch("dashboard.console.vera.events.load_event_card", AsyncMock(return_value=None)):
            assert (await owner.get(f"{PREFIX}/events/999")).status_code == 404
        assert (await owner.get(f"{PREFIX}/events", params={"before": "мусор"})).status_code == 422
        approvals = await owner.get(f"{PREFIX}/approvals")
        assert approvals.status_code == 200 and approvals.json() == {"proposals": [], "memories": []}
        hub = await owner.get(f"{PREFIX}/hub/admin")
        assert hub.json()["upstreams"] == [] and hub.json()["agents"] == [] and hub.json()["projects"]
        assert (await owner.get(f"{PREFIX}/people/search", params={"q": "я"})).json() == {"people": []}
        assert (await owner.get(f"{PREFIX}/people/search", params={"q": "никто"})).json() == {"people": []}
        assert (await owner.get(f"{PREFIX}/people/12345")).status_code == 404
        assert (await owner.get(f"{PREFIX}/duplicates/pair", params={"a": 1, "b": 2})).status_code == 404
        decided = await owner.post(f"{PREFIX}/approvals/decide", json={"kind": "proposal", "id": 7, "approve": True})
        assert decided.status_code == 409
        assert (await owner.post(f"{PREFIX}/hub/agent/rotate", json={"id": 99})).status_code == 404


async def test_missing_data_services_down_are_named_honestly(sqlite_db, monkeypatch):
    class Down:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k): raise httpx.ConnectError("secret-host:8000")

    monkeypatch.setattr("dashboard.console.vera.search._client", Down)
    from sqlalchemy.exc import OperationalError
    async with client(console_app()) as owner:
        down = await owner.post(f"{PREFIX}/search", json={"q": "привет"})
        assert down.status_code == 502 and "secret-host" not in down.text
        with patch("dashboard.console.vera.progress.get_stats",
                   AsyncMock(side_effect=OperationalError("s", {}, Exception("x")))):
            assert (await owner.get(f"{PREFIX}/progress")).status_code == 503
        stats = {"pending": 0, "error": 0, "dead": 0, "done": 0, "media_pending": 0, "media_backlog_left": 0,
                 "media_backlog_total": 0, "vision_24h": 0, "triage_1h": 0, "triage_24h": 0,
                 "ingest_1h": 0, "ingest_24h": 0, "per_source_1h": []}
        with patch("dashboard.console.vera.progress.get_stats", AsyncMock(return_value=stats)):
            progress = (await owner.get(f"{PREFIX}/progress")).json()
        assert progress["triage"]["eta_hours"] is None and progress["media"]["percent"] == 0
        assert progress["gmail"] == []


async def test_no_secrets_validation_errors_do_not_echo_what_was_sent(sqlite_db):
    async with client(console_app()) as owner:
        for path, body in ((f"{PREFIX}/connect/slack", {"token": TOKEN, "extra": 1}),
                           (f"{PREFIX}/connect/slack", {"tok": TOKEN}),
                           (f"{PREFIX}/hub/upstream", {"secret": SECRET, "slug": ["не строка"]})):
            reply = await owner.post(path, json=body)
            assert reply.status_code == 422
            assert TOKEN not in reply.text and SECRET not in reply.text
        short = await owner.post(f"{PREFIX}/connect/slack", json={"token": "x" * 301})
        assert short.status_code == 422 and "xxxx" not in short.text


async def test_hub_agent_cannot_be_granted_everything_from_the_new_screen(hub_key, sqlite_db):
    async with client(console_app()) as owner:
        reply = await owner.post(f"{PREFIX}/hub/agent", json={"name": "duet", "allow": ["*"]})
        assert reply.status_code == 422
        assert (await owner.get(f"{PREFIX}/hub/admin")).json()["agents"] == []


async def test_missing_data_every_progress_source_failure_is_an_honest_503(sqlite_db):
    stats = {"pending": 0, "error": 0, "dead": 0, "done": 0, "media_pending": 0, "media_backlog_left": 0,
             "media_backlog_total": 0, "vision_24h": 0, "triage_1h": 0, "triage_24h": 0,
             "ingest_1h": 0, "ingest_24h": 0, "per_source_1h": []}
    from sqlalchemy.exc import OperationalError
    failure = OperationalError("s", {}, Exception("secret-detail"))
    async with client(console_app()) as owner:
        with patch("dashboard.console.vera.progress.get_stats", AsyncMock(return_value=stats)):
            for target in ("is_backfill_paused", "get_backfill_max_per_hour", "list_gmail_poll_status"):
                with patch(f"dashboard.console.vera.progress.{target}", AsyncMock(side_effect=failure)):
                    reply = await owner.get(f"{PREFIX}/progress")
                    assert reply.status_code == 503 and "secret-detail" not in reply.text, target
        with patch("dashboard.console.vera.progress.get_stats", AsyncMock(return_value={})):
            assert (await owner.get(f"{PREFIX}/progress")).status_code == 503


PLANTED = {name: f"planted-{name}-9f3a1c77d2" for name in
           ("command", "env", "note", "query", "header", "hint", "secret", "host", "slack")}


async def test_no_secrets_hub_fields_never_leave_the_server_and_survive_an_edit(hub_key, sqlite_db):
    stdio = {"project": "aib", "slug": "local", "title": "Локальный", "transport": "stdio", "auth_kind": "env",
             "auth_header": PLANTED["env"].upper().replace("-", "_"),
             "command": f"run\n--token={PLANTED['command']}", "hint": PLANTED["hint"],
             "secret": PLANTED["secret"]}
    http = {"project": "aib", "slug": "remote", "title": "Удалённый", "transport": "http", "auth_kind": "header",
            "auth_header": f"X-{PLANTED['header']}", "url": f"https://aib.example/mcp?key={PLANTED['query']}",
            "secret": PLANTED["secret"]}
    async with client(console_app()) as owner:
        seen = []
        for body in (stdio, http):
            seen.append(await owner.post(f"{PREFIX}/hub/upstream", json=body))
        seen.append(await owner.post(f"{PREFIX}/hub/agent", json={"name": "duet", "allow": ["aib"],
                                                                  "note": PLANTED["note"]}))
        listing = await owner.get(f"{PREFIX}/hub/admin")
        seen.append(listing)
        data = listing.json()
        stdio_row = next(u for u in data["upstreams"] if u["slug"] == "local")
        assert stdio_row["has_command"] and stdio_row["has_hint"] and "command" not in stdio_row
        assert next(a for a in data["agents"])["has_note"] is True
        # правка без этих полей оставляет прежние значения на сервере
        edit = {"id": stdio_row["id"], "project": "aib", "slug": "local", "title": "Новое имя",
                "transport": "stdio", "auth_kind": "env"}
        seen.append(await owner.post(f"{PREFIX}/hub/upstream", json=edit))
        agent_id = data["agents"][0]["id"]
        seen.append(await owner.post(f"{PREFIX}/hub/agent", json={"id": agent_id, "allow": ["aib"]}))
        from vera_shared.hub.repo_agents import list_agents
        from vera_shared.hub.repo_upstreams import list_upstreams
        kept = next(u for u in await list_upstreams() if u.slug == "local")
        assert kept.title == "Новое имя" and PLANTED["command"] in "".join(kept.command)
        assert kept.hint == PLANTED["hint"] and kept.auth_header
        assert (await list_agents())[0].note == PLANTED["note"]
        # ошибки не повторяют ни присланное, ни хранимое
        seen.append(await owner.post(f"{PREFIX}/hub/upstream", json={**stdio, "project": PLANTED["secret"][:15]}))
        seen.append(await owner.post(f"{PREFIX}/hub/upstream", json={**stdio, "id": 999}))
        seen.append(await owner.post(f"{PREFIX}/hub/agent", json={"name": "x", "allow": [PLANTED["secret"][:20]]}))
        seen.append(await owner.post(f"{PREFIX}/hub/agent", json={"id": 999, "allow": []}))
    for reply in seen:
        flat = reply.text.lower().replace("_", "-")
        for name, value in PLANTED.items():
            assert value.lower() not in flat and value[:15].lower() not in flat, (name, reply.text)
    assert [r.status_code for r in seen[-4:]] == [422, 404, 422, 404]


async def test_no_secrets_connection_errors_are_generic(sqlite_db, monkeypatch):
    class Down:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k): raise httpx.ConnectError(f"https://{PLANTED['host']}.internal:8000 {PLANTED['slack']}")

    monkeypatch.setattr("dashboard.console.vera.search._client", Down)
    monkeypatch.setattr("dashboard.console.vera.connect.verify",
                        AsyncMock(return_value=({}, f"Slack ответил: {PLANTED['slack']} {PLANTED['host']}")))
    async with client(console_app()) as owner:
        replies = [await owner.post(f"{PREFIX}/search", json={"q": "привет"}),
                   await owner.post(f"{PREFIX}/connect/slack", json={"token": TOKEN})]
    assert [r.status_code for r in replies] == [502, 400]
    for reply in replies:
        assert PLANTED["host"] not in reply.text and PLANTED["slack"] not in reply.text and TOKEN not in reply.text


async def test_events_filters_query_only_sources_and_reuse_counts(sqlite_db, monkeypatch):
    from dashboard import stats
    from dashboard.console.vera.events import _filters
    from sqlalchemy import event
    from vera_shared.db.models import EventRow

    monkeypatch.setattr(stats, "_event_sources_cache", {"value": None, "mono": 0.0})
    async with sqlite_db() as db:
        engine = db.get_bind()
        for n, source in enumerate(("telegram", "gmail", "telegram")):
            db.add(EventRow(source=source, source_event_id=str(n), occurred_at=datetime(2026, 1, 1),
                            received_at=datetime(2026, 1, 1)))
    calls = []

    def capture(connection, cursor, statement, parameters, context, many):
        calls.append(statement.lower())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        first = await _filters()
        assert [(r["key"], r["count"]) for r in first["sources"]] == [("telegram", 2), ("gmail", 1)]
        assert await _filters() == first
        assert len(calls) == 1 and "from events group by source" in calls[0]
    finally:
        event.remove(engine, "before_cursor_execute", capture)
