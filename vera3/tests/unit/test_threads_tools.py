"""Department catalog, editor grants and connector switch enforcement."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from dashboard.console.department import factories, routing, threads_tools
from dashboard.console.studio_team import state as st
from fastapi import HTTPException
from vera_shared.hub.repo_upstreams import set_upstream_enabled
from vera_shared.threads import service

pytestmark = pytest.mark.asyncio


async def test_editor_grants_added_once_preserving_other_grants(sqlite_db):
    await st.put(routing.GRANT, "staff-beer-ai", {
        "tools": ["editor.public_search"], "documents": [], "rev": 1})
    await threads_tools.enable_editor()
    grant = await routing.grant("staff-beer-ai")
    expected = {"threads." + name for name in threads_tools.FORMS}
    assert set(grant["tools"]) == expected | {"editor.public_search"}
    await st.edit(routing.GRANT, "staff-beer-ai", grant["rev"], {
        "tools": ["editor.public_search"], "documents": []})
    await threads_tools.enable_editor()
    assert (await routing.grant("staff-beer-ai"))["tools"] == ["editor.public_search"]


async def test_tools_typed_write_classification_and_switch(sqlite_db, monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", "test-key-" * 8)
    call = AsyncMock(return_value={"id": "999"})
    monkeypatch.setattr(service, "call", call)
    assert factories.is_write("threads.publish")
    assert not factories.is_write("threads.profile")
    with pytest.raises(HTTPException, match="Включите коннектор Threads") as caught:
        await factories.execute("threads.publish", {"text": "Post"}, "operation")
    assert caught.value.status_code == 409
    call.assert_not_awaited()
    await service.ensure_connector()
    assert await factories.execute("threads.publish", {"text": "Post"}, "operation") == {"id": "999"}
    assert call.await_args.args[:2] == ("publish", {"text": "Post", "images": []})
    await set_upstream_enabled("vera", "threads", False)
    with pytest.raises(HTTPException):
        await factories.execute("threads.profile", {}, "read")
    assert call.await_count == 1


async def test_department_validation_refuses_unknown_credentials():
    with pytest.raises(HTTPException) as caught:
        factories.validate("threads.publish", {"text": "Post", "secret": "value"})
    assert caught.value.status_code == 422
