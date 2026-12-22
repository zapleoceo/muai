"""Only synthetic records, through the same HTTP transports agents use."""
from hashlib import sha256

import pytest
from test_mcp_room_auth import (
    OWNER_TOKEN,
    ROOM_CLAUDE,
    ROOM_CODEX,
    _auth,
    _open_client,
    _rpc,
)
from vera_mcp import family_tools
from vera_shared.room import tasks


@pytest.fixture
def family_client(sqlite_db, monkeypatch):
    monkeypatch.setenv("MCP_TOKENS", f"reader:{OWNER_TOKEN}")
    monkeypatch.setenv("ROOM_TOKENS", f"dot:{ROOM_CLAUDE},codex:{ROOM_CODEX}")
    return _open_client


async def _call(client, token, name, **args):
    body = _rpc("tools/call", {"name": name, "arguments": args})
    res = await client.post("/mcp", headers=_auth(token), json=body)
    return res.json()["result"]


@pytest.mark.asyncio
async def test_private_read_create_edit_and_conflict(family_client):
    async with family_client() as c:
        for tool in ("family_tree", "family_save"):
            assert (await _call(c, ROOM_CODEX, tool))["isError"]
        assert (await _call(c, OWNER_TOKEN, "room_family_add"))["isError"]

        async def save(**data):
            return await _call(c, OWNER_TOKEN, "family_save", kind="people", data=data)

        assert (await save(name="Synthetic", actor="forged"))["isError"]
        person = (await save(name="Synthetic"))["structuredContent"]
        assert person["actor"] == "reader"
        edit = {"id": person["id"], "rev": 1, "name": "Synthetic v2", "confidence": "test"}
        assert (await save(**edit))["structuredContent"]["rev"] == 2
        assert (await save(**edit))["isError"]
        tree = (await _call(c, OWNER_TOKEN, "family_tree"))["structuredContent"]
        assert tree["people"][0]["name"] == "Synthetic v2"


@pytest.mark.asyncio
@pytest.mark.parametrize("creator,task,assigned,allowed", [
    ("owner", "family-tree-example", "dot", True),
    ("vera", "family-tree-example", "dot", True),
    ("vera", "unrelated", "dot", False),
    ("dot", "family-tree-example", "dot", False),
    ("owner", "family-tree-example", "codex", False),
    ("claude-duet", "family-tree-example", "dot", False),
    ("claude-duet", "example-legacy", "dot", True),
])
async def test_room_add_only_with_assignment_and_lease(
        family_client, monkeypatch, creator, task, assigned, allowed):
    monkeypatch.setattr(family_tools, "_LEGACY", {sha256(b"example-legacy").hexdigest()})
    await tasks.open_task(room="main", task_id=task, agent=creator, paths=[],
                          title="family-tree-example", responsible=assigned)
    lease = await tasks.claim(room="main", task_id=task, agent="dot", lease_seconds=120)
    fence = lease["fencing_token"]
    async with family_client() as c:
        async def add(token=ROOM_CLAUDE, epoch=fence, **extra):
            result = await _call(c, token, "room_family_add", task_id=task,
                                 fencing_token=epoch, kind="sources",
                                 data={"title": "Private test source", **extra})
            assert "Private test source" not in str(result)
            return result

        assert (await add(ROOM_CODEX))["isError"]
        assert (await add(epoch=fence + 1))["isError"]
        result = await add()
        if allowed:
            receipt = result["structuredContent"]
            assert set(receipt) == {"id", "rev"}
            assert (await add(**receipt))["isError"]
        else:
            assert result["isError"]
        tree = (await _call(c, OWNER_TOKEN, "family_tree"))["structuredContent"]
        assert len(tree["sources"]) == int(allowed)
