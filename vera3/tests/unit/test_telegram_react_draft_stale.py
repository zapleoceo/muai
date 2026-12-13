"""A rule edited before handle() runs: the model never sees the chat (repro from review #9330)."""
from __future__ import annotations

import pytest
from test_telegram_react_draft import run, stage
from vera_shared.db import react_rules

pytestmark = pytest.mark.asyncio


async def test_allow_llm_removed_before_handle_no_model(monkeypatch, sqlite_db):
    async with stage(monkeypatch) as s:
        values = s.rule.view()
        values.pop("id")
        await react_rules.set_rule(s.rule.id, **{**values, "allow_llm": False})
        assert await run(s) == "notified_no_llm"
        assert not s.calls and not s.telegram.drafts


async def test_rule_deleted_before_handle_no_model(monkeypatch, sqlite_db):
    async with stage(monkeypatch) as s:
        await react_rules.delete_rule(s.rule.id)
        assert await run(s) == "rule_inactive"
        assert not s.calls and not s.telegram.drafts
