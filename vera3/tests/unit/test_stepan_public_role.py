from unittest.mock import AsyncMock

import pytest
from dashboard import stepan_public_role as role


@pytest.fixture
def studio(monkeypatch):
    agent = {"agent_def_id": "staff-stepan", "app": "vera", "active": True, "connectors": [],
             "persona": "demo", "model": "codex-sub/demo"}
    policy = {"rules": "public"}
    monkeypatch.setattr(role.builder, "get_agent_view", AsyncMock(return_value=agent))
    monkeypatch.setattr(role.state, "policy", AsyncMock(return_value=policy))
    return agent, policy


@pytest.mark.asyncio
async def test_live_role(studio):
    assert await role.public_role() == ("demo\npublic", "codex-sub/demo")
    role.builder.get_agent_view.assert_awaited_once_with("staff-stepan")
    studio[0].update(persona="changed", model="codex-sub/new")
    assert await role.public_role() == ("changed\npublic", "codex-sub/new")


@pytest.mark.asyncio
@pytest.mark.parametrize(("index", "change"), [
    (0, {"active": False}), (0, {"connectors": ["memory"]}), (0, {"app": "other"}),
    (0, {"agent_def_id": "other"}), (0, {"persona": ""}), (1, {"sources": ["secret"]}),
    (1, {"peers": ["other"]}), (1, {"lead": "boss"}),
])
async def test_non_public_role_is_blocked(studio, index, change):
    studio[index].update(change)
    with pytest.raises(RuntimeError):
        await role.public_role()
