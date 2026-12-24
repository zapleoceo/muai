"""H1: the hub reaches the owner's Gmail (read-only) for Duet and DOT only."""
from __future__ import annotations

import base64
import json
import logging
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import FastAPI
from ingestor_gmail import hub_http
from sqlalchemy import func, select, update
from telegram_duet_support import MCP_HEADERS, synthetic_app
from telegram_duet_support import SECRET as INTERNAL
from vera_mcp import google_hub_tools
from vera_shared.crypto import encrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.db.models_hub import HubAgentRow, HubUpstreamRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_sources import GmailAccountRow
from vera_shared.hub import google as hub
from vera_shared.hub import google_calendar as cal

pytestmark = pytest.mark.asyncio
HUB_TOKEN = "h" * 40
PATH = hub.HUB_PATH
MAILBOX = "owner@example.test"
REFRESH = "synthetic-refresh-token"
ACCESS = "synthetic-access-token"
BODY = "synthetic private mail body"
SUBJECT = "synthetic subject"


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class GoogleDouble:
    """The bottom of the real path: Google's token endpoint and Gmail REST, nothing else."""

    def __init__(self):
        self.requests = []
        self.calendar_scope = cal.CALENDAR_SCOPE

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com" and b"refresh_token=calendar-only" in request.content:
            return httpx.Response(200, json={"access_token": "events-only", "scope": self.calendar_scope})
        if request.url.host == "www.googleapis.com":
            assert request.method == "GET" and str(request.url).split("?")[0] == cal.EVENTS_URL
            assert request.headers["authorization"] == "Bearer events-only"
            assert request.url.params["singleEvents"] == "true"
            return httpx.Response(200, json={"items": [
                {"id": "one", "summary": "Synthetic appointment", "attendees": ["private"],
                 "start": {"date": "2026-12-20"}, "end": {"date": "2026-12-21"}},
                {"id": "two"}], "nextPageToken": "cursor"})
        if request.url.host == "oauth2.googleapis.com":
            ok = f"refresh_token={REFRESH}" in request.content.decode()
            return httpx.Response(200 if ok else 400,
                                  json={"access_token": ACCESS} if ok else {"error": "invalid_grant"})
        assert request.method == "GET", "the hub must never write to Gmail"
        if request.headers.get("authorization") != "Bearer " + ACCESS:
            return httpx.Response(401, json={"error": "secret google detail"})
        path = request.url.path.removeprefix("/gmail/v1/users/me/")
        if path == "messages":
            return httpx.Response(200, json={"messages": [{"id": "abc123", "threadId": "t1"}]})
        if path == "messages/abc123":
            return httpx.Response(200, json={
                "id": "abc123", "threadId": "t1", "snippet": "snip",
                "payload": {"headers": [{"name": "subject", "value": SUBJECT},
                                        {"name": "X-Other", "value": "dropped"}],
                            "mimeType": "multipart/alternative", "parts": [
                                {"mimeType": "text/plain", "body": {"data": b64(BODY)}}]}})
        return httpx.Response(404)


def headers(agent="dot", token=HUB_TOKEN):
    out = {**MCP_HEADERS, "Authorization": "Bearer " + token}
    if agent:
        out["X-Vera-Hub-Agent"] = agent
    return out


async def seed(*agents, allow=("*",), on=True, accounts=1):
    async with get_session() as db:
        db.add(HubUpstreamRow(project="personal", slug="google", title="g", transport="http",
                              url="http://mcp:8000" + PATH, auth_kind="bearer", enabled=on))
        for name in agents:
            db.add(HubAgentRow(name=name, token_hash=name.ljust(64, "0"), token_prefix="t",
                               allow=list(allow), enabled=True))
        for n in range(accounts):
            db.add(GmailAccountRow(email=MAILBOX if n == 0 else f"two{n}@example.test",
                                   refresh_token_enc=encrypt(REFRESH)))


@asynccontextmanager
async def apps(monkeypatch):
    monkeypatch.setenv("TOKEN_SECRET", "t" * 40)
    monkeypatch.setenv("GMAIL_CLIENT_ID", "client-id")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "client-secret")
    google = GoogleDouble()
    monkeypatch.setattr(hub_http, "google_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(google.handler)))
    gmail_app = FastAPI()
    gmail_app.include_router(hub_http.router())
    transport = httpx.ASGITransport(app=gmail_app)

    def local_gmail():
        return httpx.AsyncClient(transport=transport, base_url="http://test-gmail")

    monkeypatch.setattr(google_hub_tools, "gmail_client", local_gmail)
    async with synthetic_app(monkeypatch) as public:
        monkeypatch.setenv("ROOM_TOKENS", "other:" + "r" * 40 + ",hub:" + HUB_TOKEN)
        public.google = google
        public.private = local_gmail()
        yield public


async def rpc(a, method="tools/list", agent="dot", token=HUB_TOKEN, **params):
    return await a.post(PATH, headers=headers(agent, token),
                        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


async def call(a, name, agent="dot", **args):
    return await rpc(a, "tools/call", agent, name=name, arguments=args)


def payload(response):
    result = response.json()["result"]
    assert not result.get("isError"), result
    return result.get("structuredContent") or json.loads(result["content"][0]["text"])


async def test_only_read_tools_and_only_for_duet_and_dot(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as app:
        await seed("dot", "claude-duet", "other")
        for agent in ("dot", "claude-duet"):
            listed = (await rpc(app, agent=agent)).json()["result"]["tools"]
            assert sorted(t["name"] for t in listed) == sorted(hub.TOOLS)
            assert all(t["annotations"]["readOnlyHint"] for t in listed)
        assert (await rpc(app, agent="other")).status_code == 403
        # the hub names no agent on initialize and tools/list: they work, calls do not
        assert (await rpc(app, agent=None)).status_code == 200
        for agent in (None, "hub"):
            assert (await call(app, "gmail_accounts", agent=agent)).json()["result"]["isError"] is True
        assert not app.google.requests
        assert (await rpc(app, token="x" * 40)).status_code == 401
        assert (await rpc(app, token="r" * 40)).status_code == 401, "a room token is not the hub's"
        assert (await call(app, "gmail_accounts", agent="other")).status_code == 403
        assert payload(await call(app, "gmail_accounts"))["accounts"] == [MAILBOX]


async def test_no_send_no_write_tools(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as app:
        await seed("dot")
        for name in ("gmail_send", "gmail_modify", "calendar_create_event", "calendar_delete_event"):
            assert (await call(app, name, to="x@example.test")).json()["result"]["isError"] is True
        assert not app.google.requests


async def test_search_and_read_return_headers_and_text_only(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as app:
        await seed("dot")
        found = payload(await call(app, "gmail_search", query="from:someone", limit=5))["messages"]
        assert found == [{"id": "abc123", "thread_id": "t1", "headers": {"Subject": SUBJECT},
                          "snippet": "snip"}]
        read = payload(await call(app, "gmail_read", message_id="abc123"))
        assert read["text"] == BODY and read["headers"] == {"Subject": SUBJECT} and not read["truncated"]
        assert (await call(app, "gmail_read", message_id="../labels")).json()["result"]["isError"]
        assert all(r.method == "GET" or r.url.host == "oauth2.googleapis.com" for r in app.google.requests)


async def test_calendar_is_separate_read_only_and_rechecks_access(monkeypatch, sqlite_db):
    from dashboard.console import secrets_repo
    from vera_shared.timeutil import utc_naive_now

    window = {"time_min": "2026-12-20T00:00:00+07:00", "time_max": "2026-12-21T00:00:00+07:00"}
    async with apps(monkeypatch) as app:
        await seed("dot", "claude-duet", "other")

        async def refused(**kwargs):
            response = await call(app, "calendar_events", **{**window, **kwargs})
            assert response.json()["result"]["isError"]

        await refused()  # never fall back to the valid Gmail grant
        assert (await call(app, "calendar_events", agent="other", **window)).status_code == 403
        grant = encrypt(json.dumps({"email": MAILBOX, "refresh": "calendar-only"}))
        assert await secrets_repo.write_if(cal.SECRET_NAME, grant, utc_naive_now(), 0)
        for end in ("2026-12-21T10:00:00", "0", "2026-10-01T00:00:00Z", "2027-03-01T00:00:00Z"):
            await refused(time_max=end)
        assert not app.google.requests
        for agent in ("dot", "claude-duet"):
            result = payload(await call(app, "calendar_events", agent=agent, **window, limit=1, page_token="a"))
            assert result == {"events": [{"id": "one", "summary": "Synthetic appointment",
                                          "start": {"date": "2026-12-20"}, "end": {"date": "2026-12-21"}}],
                              "next_page_token": "cursor"}
            params = app.google.requests[-1].url.params
            assert params["timeMin"] == window["time_min"] and params["maxResults"] == "1"
            assert params["orderBy"] == "startTime" and params["pageToken"] == "a"
        app.google.calendar_scope += " https://www.googleapis.com/auth/calendar.events"
        await refused()
        assert app.google.requests[-1].method == "POST"  # grant rejected before events
        app.google.requests.clear()
        async with get_session() as db:
            db.add(ProjectMembershipRow(project="itstep", kind="account", key=MAILBOX.upper(), source="test"))
            records = (await db.scalars(select(McpAuditRow).where(McpAuditRow.tool == "calendar_events"))).all()
            assert records and all(row.args == {"hub": row.client.split("/")[1]} for row in records)
        await refused()
        assert not app.google.requests
        async with get_session() as db:
            await db.execute(update(HubUpstreamRow).values(enabled=False))
        assert (await call(app, "calendar_events", **window)).status_code == 403


async def test_ambiguous_account_needs_a_choice(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as app:
        await seed("dot", accounts=2)
        refused = (await call(app, "gmail_read", message_id="abc123")).json()["result"]
        assert refused["isError"] is True
        assert payload(await call(app, "gmail_read", message_id="abc123", account=MAILBOX))["id"] == "abc123"


async def test_work_mailboxes_never_reach_the_personal_hub(monkeypatch, sqlite_db):
    work_domain = "work@ITStep.org"
    work_alias = "work-alias@example.test"
    async with apps(monkeypatch) as app:
        await seed("dot", "claude-duet")
        async with get_session() as db:
            for address in (work_domain, work_alias):
                db.add(GmailAccountRow(email=address, refresh_token_enc=encrypt(REFRESH)))
            db.add(ProjectMembershipRow(
                project="itstep", kind="account", key=work_alias.upper(), source="test",
            ))

        for agent in ("dot", "claude-duet"):
            assert payload(await call(app, "gmail_accounts", agent=agent))["accounts"] == [MAILBOX]
            for address in (work_domain.lower(), work_alias):
                search = await call(app, "gmail_search", agent=agent, query="from:someone", account=address)
                read = await call(app, "gmail_read", agent=agent, message_id="abc123", account=address)
                assert search.json()["result"]["isError"] is True
                assert read.json()["result"]["isError"] is True
        assert not app.google.requests
        assert payload(await call(app, "gmail_read", message_id="abc123"))["id"] == "abc123"


async def test_the_connector_row_and_the_agent_rights_are_the_real_switch(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as app:
        await seed("dot")
        assert payload(await call(app, "gmail_accounts"))

        async def hub_row(**values):
            async with get_session() as db:
                await db.execute(update(HubUpstreamRow).where(HubUpstreamRow.slug == "google").values(**values))

        async def hub_agent(**values):
            async with get_session() as db:
                await db.execute(update(HubAgentRow).where(HubAgentRow.name == "dot").values(**values))

        for values in ({"enabled": False}, {"url": "http://mcp:8000/mcp"}):
            await hub_row(**values)
            assert (await call(app, "gmail_accounts")).status_code == 403
            await hub_row(enabled=True, url="http://mcp:8000" + PATH)
            assert payload(await call(app, "gmail_accounts"))
        await hub_agent(allow=["vera"])
        assert (await call(app, "gmail_accounts")).status_code == 403
        await hub_agent(allow=["personal/google"], enabled=False)
        assert (await call(app, "gmail_accounts")).status_code == 403
        await hub_agent(enabled=True)
        assert payload(await call(app, "gmail_accounts"))


async def test_a_session_cannot_outrun_a_revoke_inside_the_tool(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as app:
        """Even if auth let a request through, the tool re-reads the switch before touching Google."""
        await seed("dot")
        real = hub.hub_agent_may
        calls = []

        async def flaky(db, agent):
            calls.append(agent)
            return len(calls) == 1 and await real(db, agent)  # auth passes, the tool's re-check fails

        monkeypatch.setattr(hub, "hub_agent_may", flaky)
        denied = (await call(app, "gmail_search", query="x")).json()["result"]
        assert denied["isError"] is True and len(calls) == 2 and not app.google.requests


async def test_errors_are_generic_and_logs_stay_clean(monkeypatch, sqlite_db, caplog):
    async with apps(monkeypatch) as app:
        caplog.set_level(logging.DEBUG)
        await seed("dot")
        await call(app, "gmail_read", message_id="abc123")
        async with get_session() as db:
            await db.execute(update(GmailAccountRow).values(refresh_token_enc=encrypt("revoked")))
        failed = (await call(app, "gmail_read", message_id="abc123")).json()["result"]
        text = failed["content"][0]["text"]
        assert failed["isError"] and "invalid_grant" not in text and REFRESH not in text
        async with get_session() as db:
            rows = (await db.scalars(select(McpAuditRow).where(McpAuditRow.target_kind == "google_hub"))).all()
        assert rows and all(BODY not in json.dumps(r.args) and r.args == {"hub": "dot"} for r in rows)
        for secret in (BODY, REFRESH, ACCESS, HUB_TOKEN, "client-secret"):
            assert secret not in caplog.text


async def test_hub_client_reaches_gmail_end_to_end(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as app:
        """The real path: hub Registry/HttpUpstream/Catalog -> /mcp/google-hub -> Gmail (mocked)."""
        from vera_hub.catalog import Catalog
        from vera_hub.upstreams import Registry
        from vera_shared.hub.secrets import seal

        monkeypatch.setenv("HUB_SECRET_KEY", "k" * 64)
        await seed("dot")
        async with get_session() as db:
            await db.execute(update(HubUpstreamRow).where(HubUpstreamRow.slug == "google").values(
                secret_enc=seal(HUB_TOKEN)))
            rows = list((await db.scalars(select(HubUpstreamRow))).all())

        async def loader():
            return rows

        registry = Registry(loader=loader, http=httpx.AsyncClient(
            transport=app._transport, base_url="http://mcp:8000"))
        up = (await registry.upstreams())[0]
        tools = await Catalog(registry).refresh(up)
        assert sorted(t["name"] for t in tools) == sorted(hub.TOOLS)
        result = await registry.call(up, "tools/call", {"name": "gmail_read",
                                                        "arguments": {"message_id": "abc123"}}, agent="dot")
        assert not result.get("isError") and result["structuredContent"]["text"] == BODY
        refused = await registry.call(up, "tools/call", {"name": "gmail_accounts", "arguments": {}})
        assert refused["isError"] is True
        await registry.close()
        async with get_session() as db:
            assert await db.scalar(select(func.count(McpAuditRow.id)).where(
                McpAuditRow.client == "hub/dot")) == 1


async def test_private_path_refuses_everyone_but_the_mcp_service(monkeypatch, sqlite_db):
    async with apps(monkeypatch) as app:
        await seed("dot")
        for extra in ({}, {"X-Internal-Secret": "wrong"}):
            assert (await app.private.post("/hub/accounts", json={}, headers={
                **extra, "X-Vera-Hub-Agent": "dot"})).status_code == 401
        ok = {"X-Internal-Secret": INTERNAL}
        for agent in ("other", ""):
            assert (await app.private.post("/hub/accounts", json={}, headers={
                **ok, "X-Vera-Hub-Agent": agent})).status_code == 403
        for operation in ("send", "labels", "calendar_create", "calendar_update", "calendar_delete"):
            assert (await app.private.post(f"/hub/{operation}", json={}, headers={
                **ok, "X-Vera-Hub-Agent": "dot"})).status_code == 403
        assert not app.google.requests, "refused before touching Google"
        good = {**ok, "X-Vera-Hub-Agent": "dot"}
        assert (await app.private.post("/hub/accounts", json={}, headers=good)).json() == {
            "accounts": [MAILBOX]}
        async with get_session() as db:
            await db.execute(update(HubUpstreamRow).where(HubUpstreamRow.slug == "google").values(
                enabled=False))
        assert (await app.private.post("/hub/accounts", json={}, headers=good)).status_code == 401
