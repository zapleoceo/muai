"""Настройки серверных разработчиков в Пульте: доступ, проверка моделей и защита от чужой правки."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import broker_models, broker_resources
from dashboard.console.server_developer_models import AWAY
from fastapi import HTTPException
from vera_shared.llm.templates_executor import RULES
from vera_shared.office.executors.broker_prompt import WORKSPACE_RULES
from vera_shared.office.executors.developer_settings import (
    DeveloperSettings,
    save_developer,
    saved_developers,
)

pytestmark = pytest.mark.asyncio
PATH = "/console/api/agents/developers"
MODELS = [{"id": name, "provider": name.partition("/")[0], "enabled": True,
           "price": {"kind": "subscription" if "-sub/" in name else "litellm"}, **more}
          for name, more in {
              "codex-sub/gpt-6.2-astra": {"offered": True}, "codex-sub/gpt-6.1-sol": {},
              "codex-sub/gpt-off": {"enabled": False}, "codex-sub/gpt-new": {"enabled": False, "source": "account"},
              "codex-sub/gpt-gone": {"offered": False}, "claude-sub/claude-opus-5-6": {},
              "gemini/other": {}, "openrouter/vendor/small": {"price": {"kind": "free"}}}.items()]
PAGE = {"models": MODELS, "providers": []}
ACCOUNTS = {"accounts": [
    {"provider": "codex-sub", "account_id": "owner", "name": "CODEX_A", "account_models": None},
    *({"provider": "claude-sub", "account_id": key, "name": "CLAUDE_A",
       "account_models": {"models": [{"id": "claude-sub/claude-opus-5-6"}] if key == "claude-2" else []}}
      for key in ("claude-2", "owner"))]}


@pytest.fixture
def broker(monkeypatch, sqlite_db):
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", "broker-codex=codex:gpt-6.1-sol@owner/3")
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai")
    monkeypatch.setenv("OFFICE_DISPATCH_CANARY", "aibroker")
    listed = AsyncMock(return_value=PAGE)
    monkeypatch.setattr(broker_resources, "subscriptions", AsyncMock(return_value=ACCOUNTS))
    monkeypatch.setattr(broker_models, "broker_model_list", listed)
    return listed


def _body(**changes):
    return {"principal": "broker-codex", "model": "gpt-6.2-astra", "models": ["gpt-6.2-astra", "gpt-6.1-sol"],
            "model_limits": {"gpt-6.2-astra": 1, "gpt-6.1-sol": 7}, "wall_timeout_s": 5400,
            "expected_version": 0, **changes}


async def test_the_owner_reads_and_saves(broker):
    app = console_app()
    async with client(app, signed_in=False) as api:
        assert (await api.get(PATH)).status_code == 401
        assert (await api.post(PATH, json=_body())).status_code == 401
    async with client(app) as api:
        page = (await api.get(PATH)).json()
        assert page["items"] == [{"principal": "broker-codex", "name": "Codex", "provider": "codex-sub",
                                  "model": "gpt-6.1-sol", "models": None, "version": 0, "wall_timeout_s": 10_800,
                                  "limit_max": 16, "choices": [
                                      {"name": "gpt-6.1-sol", "on": True, "limit": 3, "why": None},
                                      {"name": "gpt-6.2-astra", "on": True, "limit": 3, "why": None}]}]
        assert page["projects"] == ["aibroker", "muai"] and page["models_known"]
        assert [rule["id"] for rule in page["rules"]] == list(RULES)
        assert (await api.post(PATH, json=_body(), headers={"origin": "https://invalid.example"})).status_code == 403
        assert (await api.post(PATH, json=_body())).json() == {"version": 1}
        assert (await api.post(PATH, json=_body())).status_code == 409
        row = (await api.get(PATH)).json()["items"][0]
        assert (row["model"], row["wall_timeout_s"], row["version"]) == ("gpt-6.2-astra", 5400, 1)
        assert [(one["name"], one["limit"]) for one in row["choices"]] == [("gpt-6.2-astra", 1), ("gpt-6.1-sol", 7)]
    saved = (await saved_developers())["broker-codex"].settings
    assert saved.max_parallel == 7  # скрытый общий предел не режет число у модели


@pytest.mark.parametrize("start", [3, 2])
async def test_a_raised_limit_put_back_restores_the_hidden_shared_limit(broker, start):
    await save_developer("broker-codex", DeveloperSettings("gpt-6.1-sol", None, start), 0)
    shared = []
    async with client(console_app()) as api:
        for version, limit in ((1, 7), (2, 2)):
            body = _body(model="gpt-6.1-sol", models=None, model_limits={"gpt-6.1-sol": limit}, expected_version=version)
            assert (await api.post(PATH, json=body)).status_code == 200
            shared.append((await saved_developers())["broker-codex"].settings.max_parallel)
    assert shared == [7, 3]  # поднятый предел вернулся к значению из .env


async def test_the_reserve_is_one_for_all_developers(broker):
    path, body = PATH + "/reserve", {"percent": 7.5, "expected_version": 0}
    async with client(console_app(), signed_in=False) as api:
        assert (await api.post(path, json=body)).status_code == 401
    async with client(console_app()) as api:
        assert (await api.get(PATH)).json()["reserve"] == {"percent": 5.0, "version": 0}
        assert (await api.post(path, json=body, headers={"origin": "https://invalid.example"})).status_code == 403
        for wrong in ({"percent": -1}, {"percent": 100}, {"percent": "5"}, {"extra": 1}):
            assert (await api.post(path, json={**body, **wrong})).status_code == 422
        assert (await api.post(path, json=body)).json() == {"version": 1}
        assert (await api.post(path, json=body)).status_code == 409
        assert (await api.get(PATH)).json()["reserve"] == {"percent": 7.5, "version": 1}


async def test_a_ticked_model_that_is_gone_stays_with_a_note(broker):
    models = ("gpt-6.1-sol", "gpt-gone")
    await save_developer("broker-codex", DeveloperSettings("gpt-6.1-sol", models, 2), 0)
    async with client(console_app()) as api:
        row = (await api.get(PATH)).json()["items"][0]
        assert {one["name"]: (one["on"], one["why"]) for one in row["choices"]} == {
            "gpt-6.1-sol": (True, None), "gpt-gone": (True, AWAY), "gpt-6.2-astra": (False, None)}


async def test_the_sample_is_what_the_model_gets_and_follows_the_saved_rules(broker):
    sample = {"principal": "broker-codex", "project": "muai"}
    async with client(console_app()) as api:
        before = (await api.get(PATH + "/sample", params=sample)).json()["text"]
        for part in (WORKSPACE_RULES, *(RULES[key][1] for key in ("executor-rules", "executor-rules-muai"))):
            assert part in before
        assert RULES["executor-rules-aibroker"][1] not in before
        edit = {"project": "vera", "id": "executor-rules", "prompt": "Новые общие правила", "expected_version": 0}
        assert (await api.post("/console/api/agents/prompts", json=edit)).json()["version"] == 1
        after = (await api.get(PATH + "/sample", params=sample)).json()["text"]
        assert "Новые общие правила" in after and RULES["executor-rules"][1] not in after
        now = (await api.get("/console/api/agents/prompts/compare", params={"kind": "tool", "id": "executor-rules"})).json()
        back = {"kind": "tool", "id": "executor-rules", "action": "take", "expected_version": 1,
                "template_sha": now["template_sha"]}
        assert (await api.post("/console/api/agents/prompts/choice", json=back)).json()["prompt"] == RULES["executor-rules"][1]
        assert (await api.get(PATH + "/sample", params={**sample, "principal": "broker-x"})).status_code == 404


@pytest.mark.parametrize(("changes", "status"), [
    ({"principal": "broker-other"}, 404), ({"models": ["gpt-6.1-sol"]}, 422), ({"model_limits": {"gpt-6.1-sol": 0}}, 422),
    ({"model_limits": {"gpt-6.1-sol": 17}}, 422), ({"wall_timeout_s": 10801}, 422), ({"projects": ["muai"]}, 422), ({"models": []}, 422), ({"extra": 1}, 422),
    ({"model": "claude-opus-5-6", "models": None}, 422), ({"model": "gpt-gone", "models": None}, 422)])
async def test_wrong_values_change_nothing(broker, changes, status):
    async with client(console_app()) as api:
        assert (await api.post(PATH, json=_body(**changes))).status_code == status
        assert (await api.get(PATH)).json()["items"][0]["version"] == 0


async def test_a_silent_broker_still_lets_the_count_change(broker):
    broker.side_effect = HTTPException(503, "offline")
    async with client(console_app()) as api:
        assert not (await api.get(PATH)).json()["models_known"]
        same = _body(model="gpt-6.1-sol", models=None, model_limits={"gpt-6.1-sol": 5})
        assert (await api.post(PATH, json=same)).json() == {"version": 1}
        assert (await api.get(PATH)).json()["items"][0]["choices"][0]["limit"] == 5
        assert (await api.post(PATH, json=_body(expected_version=1))).status_code == 503


async def test_unknown_accounts_leave_the_models_of_the_provider(broker, monkeypatch):
    monkeypatch.setattr(broker_resources, "subscriptions", AsyncMock(side_effect=HTTPException(503, "offline")))
    async with client(console_app()) as api:
        choices = (await api.get(PATH)).json()["items"][0]["choices"]
        assert [one["name"] for one in choices] == ["gpt-6.1-sol", "gpt-6.2-astra"]
        assert (await api.post(PATH, json=_body())).status_code == 200


async def test_the_kimi_developer_has_one_pinned_model(broker, monkeypatch):
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", "broker-opencode-kimi=opencode:kimi-k3.1-pro@owner/1")
    async with client(console_app()) as api:
        item, = (await api.get(PATH)).json()["items"]
        assert (await api.post(PATH, json=_body(
            principal="broker-opencode-kimi", model="kimi-k3.1-pro", models=None,
            model_limits={"kimi-k3.1-pro": 1}))).status_code == 200
    assert (item["name"], item["provider"], item["limit_max"]) == ("OpenCode", "opencode-sub", 1)
    assert [one["name"] for one in item["choices"]] == ["kimi-k3.1-pro"]
