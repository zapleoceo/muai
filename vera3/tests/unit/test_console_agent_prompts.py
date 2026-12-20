"""Owner-only access, partial project failure and cross-project revision isolation."""
from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import sniffer
from fastapi import HTTPException
from vera_shared.llm import agent_registry

pytestmark = pytest.mark.asyncio
PATH = "/console/api/agents/prompts"


def row(**changes):
    return {"id": "finance", "name": "Fixture", "workflow": "finance", "version": 3,
            "prompt": "Check {item}", "queue": "agent.office", "fields": ["item"], **changes}


async def test_prompts_read_and_write_are_scoped(sqlite_db, monkeypatch):
    app = console_app()
    monkeypatch.setattr(agent_registry, "list_agents", AsyncMock(return_value=[row()]))
    update = AsyncMock(return_value=row(version=4, prompt="New {item}"))
    monkeypatch.setattr(agent_registry, "save_prompt", update)
    remote = AsyncMock(return_value={"items": [row(prompt="Other", extra="private", queue=None)]})
    monkeypatch.setattr(sniffer, "_call", remote)
    body = {"project": "vera", "id": "finance", "prompt": "New {item}", "expected_version": 3}
    async with client(app, signed_in=False) as api:
        assert (await api.get(PATH)).status_code == 401
        assert (await api.post(PATH, json=body)).status_code == 401
    async with client(app) as api:
        page = await api.get(PATH)
        assert page.headers["cache-control"].startswith("no-store")
        assert "private" not in page.text
        assert [x["project"] for x in page.json()["items"]] == ["vera", "sniffer"]
        assert (await api.post(PATH, json=body, headers={"origin": "https://invalid.example"})).status_code == 403
        for invalid in [{"project": "sim"}, {"project": "veranda"}, {"id": "../agent"}, {"expected_version": -1},
                        {"prompt": " "}, {"prompt": "x" * 20001}, {"queue": "agent.other"}]:
            assert (await api.post(PATH, json={**body, **invalid})).status_code == 422
        update.assert_not_awaited()
        assert (await api.post(PATH, json=body)).json()["version"] == 4
        update.assert_awaited_once_with("finance", "New {item}", 3)
        update.side_effect = RuntimeError("private")
        failure = await api.post(PATH, json=body)
        assert failure.status_code == 409 and "private" not in failure.text
        body["project"] = "sniffer"
        remote.return_value = {"error": "version_conflict"}
        assert (await api.post(PATH, json=body)).status_code == 409
        remote.return_value = row(version=4)
        assert (await api.post(PATH, json=body)).json()["project"] == "sniffer"
        remote.assert_awaited_with("update_broker_agent",
                                   {"agent_id": "finance", "prompt": "New {item}", "expected_version": 3})
        remote.side_effect = HTTPException(503, "private")
        result = (await api.get(PATH)).json()
        assert result["unavailable"] == ["sniffer"]
        assert result["items"] == [{"project": "vera", **row()}]


async def test_real_vera_registry_is_complete_and_preserves_template_fields(sqlite_db, monkeypatch):
    remote = AsyncMock(side_effect=HTTPException(503, "offline"))
    monkeypatch.setattr(sniffer, "_call", remote)
    async with client(console_app()) as api:
        catalog = (await api.get(PATH)).json()
        assert catalog["unavailable"] == ["sniffer"]
        entries = {item["id"]: item for item in catalog["items"]}
        assert set(entries) == set(agent_registry.CATALOG)
        target = next(row for row in entries.values() if row["fields"])
        body = {"project": "vera", "id": target["id"], "prompt": "No placeholders", "expected_version": 0}
        assert (await api.post(PATH, json=body)).status_code == 422
        body["prompt"] = "Fixture " + target["prompt"]
        assert (await api.post(PATH, json=body)).json()["version"] == 1
        assert (await api.post(PATH, json=body)).status_code == 409
        assert (await agent_registry.get_agent(target["id"]))["prompt"] == body["prompt"]
