"""Which server holds which tool and which credential reaches which server, taken from build_app.

A union over the servers would not notice a tool that moved to a less privileged one, so each server
has its own exact set. The room server's set is the table of test_read_contract.py."""
from types import SimpleNamespace

import httpx
import pytest
from starlette.responses import JSONResponse
from test_read_contract import ROOM_TOOL_NAMES, surface_on
from vera_mcp import server

# The owner's memory has no «личное» filter: whoever reaches this server reads all of it.
MEMORY = """search find recent_events get_event list_sources entity_find entity_context graph_neighbours
timeline sql_query audit_log event_participants co_occurrence remember update_event hide_event unhide_event
entity_rename entity_add_alias relationship_set relationship_retire entity_merge entity_unmerge undo
voice_speaker_set entity_add_nickname family_tree family_save pult_catalog pult_call"""
SERVERS = {
    "vera": MEMORY,
    "vera-telegram": """telegram_chats telegram_history telegram_search telegram_send_status
        telegram_send_prepare telegram_send telegram_rules_list telegram_rule_set telegram_rule_delete""",
    "vera-telegram-hub": """telegram_chats telegram_history telegram_search telegram_send_status
        telegram_send_prepare telegram_send_check telegram_file telegram_upload_part telegram_scheduled""",
    "vera-google-hub": "gmail_accounts gmail_search gmail_read calendar_events",
    "vera-wiki-hub": """wiki_topics wiki_topic wiki_search wiki_section_create wiki_note_add wiki_note_edit
        wiki_note_retract wiki_note_history wiki_attachment_list wiki_attachment_file wiki_attachment_attach
        wiki_attachment_detach wiki_photo_section""",
}
MCP, MEM, TG, HUB_TG, HUB_GOOGLE, HUB_WIKI, OFFICE = (
    "/mcp", "/mcp/memory", "/mcp/telegram", "/mcp/telegram-hub", "/mcp/google-hub", "/mcp/wiki-hub",
    "/office/v1/tasks")
PATHS = (MCP, MEM, TG, HUB_TG, HUB_GOOGLE, HUB_WIKI, OFFICE)
# The hub has one token of each kind: the two sets may not share a value.
OWNER, ROOM, QA, HUB, HUB_MEMORY, SERVICE = (name * 40 for name in "orqhms")
# grant token -> resource realm it was issued for and its scopes
GRANTS = {
    "room-grant": ("room", ("room:read",)),
    "memory-grant": ("memory", ("memory:read", "memory:write")),
    "half-memory-grant": ("memory", ("memory:read",)),
    "telegram-grant": ("telegram", ("telegram:read",)),
    "foreign-grant": ("elsewhere", ("room:read", "memory:read", "memory:write")),
}
# (token, path) -> the server reached. Every pair that is not here must be refused.
REACHES = {
    (OWNER, MCP): "vera", (OWNER, MEM): "vera", (ROOM, MCP): "vera-room",
    (QA, MCP): 403,  # the token of the removed reviewer: its server is gone, the room and the memory stay closed
    (HUB, MCP): "vera-room", (HUB, HUB_TG): "vera-telegram-hub", (HUB, HUB_GOOGLE): "vera-google-hub",
    (HUB, HUB_WIKI): "vera-wiki-hub",
    (HUB_MEMORY, MCP): "vera", (HUB_MEMORY, MEM): "vera",
    (HUB_MEMORY, HUB_TG): "vera-telegram-hub", (HUB_MEMORY, HUB_GOOGLE): "vera-google-hub",
    (HUB_MEMORY, HUB_WIKI): "vera-wiki-hub",
    ("room-grant", MCP): "vera-room", ("memory-grant", MEM): "vera",
    ("telegram-grant", TG): "vera-telegram",
    (SERVICE, OFFICE): 422,  # past the token check, the intake refuses the empty body itself
}


class _Grants:
    """The OAuth provider as the middleware sees it: a grant opens the resource it was issued for."""

    def _of(self, token, realm=None):
        issued, scopes = GRANTS.get(token, (None, ()))
        if issued is None or (realm and issued != realm):
            return None
        resource = "https://dima.veranda.my/mcp" if issued == "room" else issued
        return SimpleNamespace(client_id="fixture", subject="claude-duet", scopes=list(scopes), resource=resource)

    async def load_access_token(self, token):
        return self._of(token)

    async def load_memory_token(self, token):
        return self._of(token, "memory")

    async def load_telegram_token(self, token):
        return self._of(token, "telegram")


@pytest.fixture
def built(monkeypatch, sqlite_db):
    """build_app as deployed, each server replaced by an app that only says its name."""
    surface_on(monkeypatch)
    monkeypatch.setenv("MCP_TOKENS", f"claude:{OWNER},hub:{HUB_MEMORY}")
    monkeypatch.setenv("ROOM_TOKENS", f"claude:{ROOM},office-qa:{QA},hub:{HUB}")
    monkeypatch.setenv("OFFICE_SERVICE_TOKENS", f"vbot:Veranda:{SERVICE}")
    monkeypatch.setenv("ROOM_OAUTH_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", "duet-client")
    monkeypatch.setattr(server, "room_oauth_enabled", lambda: True)
    monkeypatch.setattr(server, "RoomOAuthProvider", _Grants)
    servers = {}

    def stub(mcp):
        servers[mcp.name] = mcp

        async def app(scope, receive, send):
            await JSONResponse({"server": mcp.name})(scope, receive, send)
        return app

    monkeypatch.setattr(server, "_http_app", stub)
    return server.build_app(), servers


def test_each_server_holds_exactly_its_own_tools(built):
    _, servers = built
    expected = {name: set(tools.split()) for name, tools in SERVERS.items()}
    expected["vera-room"] = ROOM_TOOL_NAMES
    assert {name: set(mcp._tool_manager._tools) for name, mcp in servers.items()} == expected


async def _reached(client, path, token, agent=None) -> str | int:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if agent:
        headers["X-Vera-Hub-Agent"] = agent
    reply = await client.post(path, headers=headers, json={})
    return reply.json()["server"] if reply.status_code == 200 else reply.status_code


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.mark.asyncio
async def test_a_credential_reaches_only_its_own_server(built):
    app, _ = built
    tokens = (None, "x" * 40, OWNER, ROOM, QA, HUB, HUB_MEMORY, SERVICE, *GRANTS)
    async with _client(app) as client:
        for token in tokens:
            for path in PATHS:
                got = await _reached(client, path, token)
                assert got == REACHES.get((token, path), 401), (token, path, got)


@pytest.mark.asyncio
async def test_a_hub_agent_without_the_grant_is_refused(built):
    """A foreign agent name, and Duet or DOT while the hub has not let them use the connector."""
    app, _ = built
    async with _client(app) as client:
        for path in (HUB_TG, HUB_GOOGLE, HUB_WIKI):
            for agent in ("codex", "claude", "dot", "claude-duet"):
                assert await _reached(client, path, HUB, agent) == 403, (path, agent)
