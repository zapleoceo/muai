"""Инструменты реестра включаются поимённо: OFFICE_EXECUTOR_TOOLS — список принципалов."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from vera_mcp import office_executor_tools as tools
from vera_mcp.auth import CLIENT_SCOPE_KEY


def _ctx(principal: str) -> SimpleNamespace:
    request = SimpleNamespace(scope={CLIENT_SCOPE_KEY: principal})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


def test_allowed_principals_come_from_the_flag(monkeypatch) -> None:
    monkeypatch.delenv(tools.ENV, raising=False)
    assert not tools.enabled() and tools.allowed_principals() == frozenset()
    monkeypatch.setenv(tools.ENV, " claude, ,codex ")
    assert tools.enabled() and tools.allowed_principals() == {"claude", "codex"}


@pytest.mark.asyncio
async def test_only_listed_principals_may_call(monkeypatch) -> None:
    monkeypatch.setenv(tools.ENV, "claude")
    calls = []

    async def wait(principal, instance):
        calls.append(principal)
        return {"offers": [], "probes": [], "cursor": "1", "status": "enrolling",
                "ready_until": None}

    monkeypatch.setattr(tools.probing, "office_wait", wait)
    assert (await tools.office_wait(_ctx("claude"), "li_x~s"))["ok"]
    with pytest.raises(PermissionError, match="not enabled for codex"):
        await tools.office_wait(_ctx("codex"), "li_x~s")
    assert calls == ["claude"]
