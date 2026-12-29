"""Настройки серверных разработчиков в Пульте: доступ, проверка моделей и защита от чужой правки."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import broker_models
from fastapi import HTTPException

pytestmark = pytest.mark.asyncio
PATH = "/console/api/agents/developers"
MODELS = [{"id": "codex-sub/gpt-6.2-astra", "enabled": True, "offered": True},
          {"id": "codex-sub/gpt-6.1-sol", "enabled": True},
          {"id": "codex-sub/gpt-off", "enabled": False}, {"id": "codex-sub/gpt-gone", "enabled": True, "offered": False},
          {"id": "claude-sub/claude-opus-5-6", "enabled": True}, {"id": "gemini/other", "enabled": True}]


@pytest.fixture
def broker(monkeypatch, sqlite_db):
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", "broker-codex=codex:gpt-6.1-sol@owner/3")
    listed = AsyncMock(return_value={"models": MODELS, "providers": []})
    monkeypatch.setattr(broker_models, "broker_model_list", listed)
    return listed


def _body(**changes):
    return {"principal": "broker-codex", "model": "gpt-6.2-astra", "models": ["gpt-6.2-astra", "gpt-6.1-sol"],
            "max_parallel": 7, "expected_version": 0, **changes}


async def test_the_owner_reads_and_saves(broker):
    app = console_app()
    async with client(app, signed_in=False) as api:
        assert (await api.get(PATH)).status_code == 401
        assert (await api.post(PATH, json=_body())).status_code == 401
    async with client(app) as api:
        page = (await api.get(PATH)).json()
        assert page["items"] == [{"principal": "broker-codex", "name": "Codex", "provider": "codex-sub",
                                  "model": "gpt-6.1-sol", "models": None, "max_parallel": 3, "version": 0}]
        assert page["offered"] == {"codex-sub": ["gpt-6.1-sol", "gpt-6.2-astra"], "claude-sub": ["claude-opus-5-6"]}
        assert (await api.post(PATH, json=_body(), headers={"origin": "https://invalid.example"})).status_code == 403
        assert (await api.post(PATH, json=_body())).json()["item"]["version"] == 1
        assert (await api.post(PATH, json=_body())).status_code == 409
        row = (await api.get(PATH)).json()["items"][0]
        assert (row["model"], row["max_parallel"], row["version"]) == ("gpt-6.2-astra", 7, 1)


@pytest.mark.parametrize(("changes", "status"), [
    ({"principal": "broker-other"}, 404), ({"models": ["gpt-6.1-sol"]}, 422), ({"max_parallel": 0}, 422),
    ({"max_parallel": 17}, 422), ({"models": []}, 422), ({"extra": 1}, 422),
    ({"model": "claude-opus-5-6", "models": None}, 422), ({"model": "gpt-gone", "models": None}, 422)])
async def test_wrong_values_change_nothing(broker, changes, status):
    async with client(console_app()) as api:
        assert (await api.post(PATH, json=_body(**changes))).status_code == status
        assert (await api.get(PATH)).json()["items"][0]["version"] == 0


async def test_a_silent_broker_still_lets_the_count_change(broker):
    broker.side_effect = HTTPException(503, "offline")
    async with client(console_app()) as api:
        assert (await api.get(PATH)).json()["offered"] is None
        same = _body(model="gpt-6.1-sol", models=None, max_parallel=5)
        assert (await api.post(PATH, json=same)).json()["item"]["max_parallel"] == 5
        assert (await api.post(PATH, json=_body(expected_version=1))).status_code == 503
