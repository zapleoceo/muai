"""Настройки серверных разработчиков в Пульте: доступ, проверка моделей и защита от чужой правки."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from console_kit import client, console_app
from dashboard.console import broker_models, broker_resources
from dashboard.console.server_developer_models import GONE, OFF, UNTESTED
from fastapi import HTTPException
from vera_shared.llm.templates_executor import RULES
from vera_shared.office.executors.broker_prompt import WORKSPACE_RULES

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
            "max_parallel": 7, "projects": ["muai"], "wall_timeout_s": 5400, "idle_timeout_s": 900, "effort": "high",
            "expected_version": 0, **changes}


async def test_the_owner_reads_and_saves(broker):
    app = console_app()
    async with client(app, signed_in=False) as api:
        assert (await api.get(PATH)).status_code == 401
        assert (await api.post(PATH, json=_body())).status_code == 401
    async with client(app) as api:
        page = (await api.get(PATH)).json()
        assert page["items"] == [{"principal": "broker-codex", "name": "Codex", "provider": "codex-sub",
                                  "model": "gpt-6.1-sol", "models": None, "max_parallel": 3, "version": 0,
                                  "projects": None, "wall_timeout_s": 10_800, "idle_timeout_s": 10_800, "effort": None, "account": "owner"}]
        assert page["projects"] == ["aibroker", "muai"] and "office-proposed/*.patch" in page["workspace_rules"]
        assert [rule["id"] for rule in page["rules"]] == list(RULES)
        assert [(g["provider"], g["account_id"], g["subscription"]) for g in page["catalog"]] == [
            ("claude-sub", "claude-2", True), ("claude-sub", "owner", True), ("codex-sub", "owner", True),
            ("gemini", None, False), ("openrouter", None, False)]
        assert [{m["name"]: m["why"] for m in g["models"]} for g in page["catalog"]] == [
            {"claude-opus-5-6": None}, {"claude-opus-5-6": GONE},
            {"gpt-6.1-sol": None, "gpt-6.2-astra": None, "gpt-gone": GONE, "gpt-new": UNTESTED, "gpt-off": OFF},
            {"other": None}, {"vendor/small": None}]
        assert (await api.post(PATH, json=_body(), headers={"origin": "https://invalid.example"})).status_code == 403
        assert (await api.post(PATH, json=_body())).json()["item"]["version"] == 1
        assert (await api.post(PATH, json=_body())).status_code == 409
        row = (await api.get(PATH)).json()["items"][0]
        assert (row["model"], row["max_parallel"], row["version"]) == ("gpt-6.2-astra", 7, 1)
        assert (row["projects"], row["wall_timeout_s"], row["idle_timeout_s"], row["effort"]) == (
            ["muai"], 5400, 900, "high")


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
    ({"principal": "broker-other"}, 404), ({"models": ["gpt-6.1-sol"]}, 422), ({"max_parallel": 0}, 422),
    ({"max_parallel": 17}, 422), ({"projects": []}, 422), ({"projects": ["family"]}, 422),
    ({"wall_timeout_s": 10801}, 422), ({"idle_timeout_s": 1}, 422), ({"effort": "ultra"}, 422), ({"models": []}, 422), ({"extra": 1}, 422),
    ({"model": "claude-opus-5-6", "models": None}, 422), ({"model": "gpt-gone", "models": None}, 422)])
async def test_wrong_values_change_nothing(broker, changes, status):
    async with client(console_app()) as api:
        assert (await api.post(PATH, json=_body(**changes))).status_code == status
        assert (await api.get(PATH)).json()["items"][0]["version"] == 0


async def test_a_silent_broker_still_lets_the_count_change(broker):
    broker.side_effect = HTTPException(503, "offline")
    async with client(console_app()) as api:
        assert (await api.get(PATH)).json()["catalog"] is None
        same = _body(model="gpt-6.1-sol", models=None, max_parallel=5)
        assert (await api.post(PATH, json=same)).json()["item"]["max_parallel"] == 5
        assert (await api.post(PATH, json=_body(expected_version=1))).status_code == 503


async def test_unknown_accounts_leave_one_group_per_subscription(broker, monkeypatch):
    monkeypatch.setattr(broker_resources, "subscriptions", AsyncMock(side_effect=HTTPException(503, "offline")))
    async with client(console_app()) as api:
        groups = (await api.get(PATH)).json()["catalog"]
        assert [(g["provider"], g["account_id"]) for g in groups] == [
            (name, None) for name in ("claude-sub", "codex-sub", "gemini", "openrouter")]
        assert (await api.post(PATH, json=_body())).status_code == 200


async def test_the_kimi_developer_is_listed_by_its_own_name(broker, monkeypatch):
    monkeypatch.setenv("OFFICE_BROKER_EXECUTORS", "broker-opencode-kimi=opencode:kimi-k3.1-pro@owner/1")
    async with client(console_app()) as api:
        item, = (await api.get(PATH)).json()["items"]
    assert (item["name"], item["provider"], item["model"]) == ("Kimi", "opencode-sub", "kimi-k3.1-pro")
