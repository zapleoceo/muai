"""Role contract of the department engine: registration and durable intake."""
from __future__ import annotations

import pytest
from dashboard.console.department import roles, routing
from dashboard.console.studio_team import state as st
from fastapi import HTTPException

pytestmark = pytest.mark.asyncio


@pytest.fixture
def role(monkeypatch):
    monkeypatch.setattr(roles, "ROLES", {})

    async def prepare(row):
        return roles.Request([{"role": "user", "content": row["data"]["payload"]["goal"]}])

    async def apply(row, answer):
        return roles.Done(answer.text)

    return roles.register(roles.Role("pm", "Менеджер проекта", "agent.office.pm", prepare, apply))


async def test_a_role_id_has_one_owner(role):
    assert roles.register(role) is role
    with pytest.raises(ValueError):
        roles.register(roles.Role("pm", "Другой", "q", role.prepare, role.apply))


async def test_enqueue_keeps_one_receipt(sqlite_db, role):
    row = await roles.enqueue("pm", "office", "brief", "t1", {"goal": "x"})
    assert (row["state"], row["role"], row["agent"], row["duty"]) == ("queued", "pm", "pm", None)
    assert await roles.enqueue("pm", "office", "brief", "t1", {"goal": "x"}) == row
    with pytest.raises(HTTPException) as err:
        await roles.enqueue("pm", "office", "brief", "t1", {"goal": "y"})
    assert err.value.status_code == 409
    assert len(await st.rows(routing.EVENT)) == 1


async def test_enqueue_joins_the_callers_transaction(sqlite_db, role):
    with pytest.raises(RuntimeError):
        async with st.atomic():
            await roles.enqueue("pm", "office", "brief", "t2", {"goal": "x"})
            raise RuntimeError
    assert await st.rows(routing.EVENT) == []
