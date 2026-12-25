"""A rule edited before handle() runs: the model never sees the chat (repro from review #9330)."""
from __future__ import annotations

import pytest
from bot_telegram import react_draft
from ingestor_telegram import duet_dialogs, react_http
from test_telegram_react_draft import run, stage
from vera_shared.db import react_context, react_rules
from vera_shared.db.duet_usage import Denied

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_awake")]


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


@pytest.mark.parametrize("change", ["exclude_chat", "higher_priority"])
@pytest.mark.parametrize("when", ["before_handle", "reading_context", "composing", "listing_dialogs"])
async def test_draft_stops_when_original_rule_no_longer_wins(monkeypatch, sqlite_db, change, when):
    async with stage(monkeypatch) as s:
        async def edit():
            if change == "exclude_chat":
                values = s.rule.view()
                values.pop("id")
                await react_rules.set_rule(s.rule.id, **{**values, "chat_ids": [-77777]})
            else:
                # Even another draft rule with model consent cannot inherit this draft.
                await react_rules.set_rule(name="Other", action="draft", allow_llm=True,
                                           chat_ids=[s.incoming.chat_id], priority=s.rule.priority - 1)

        if when == "before_handle":
            await edit()
        else:
            module, name = {
                "reading_context": (react_context, "chat_lines"),
                "composing": (react_draft, "compose"),
                "listing_dialogs": (duet_dialogs, "find_dialog"),
            }[when]
            original = getattr(module, name)

            async def finish_then_edit(*args, **kwargs):
                result = await original(*args, **kwargs)
                await edit()
                return result

            monkeypatch.setattr(module, name, finish_then_edit)

        if when == "composing":
            async def no_http(*args, **kwargs):
                pytest.fail("An invalidated draft must not leave the bot")

            monkeypatch.setattr(react_draft, "save_in_chat", no_http)

        assert await run(s) == "rule_inactive"
        assert len(s.calls) == (1 if when in ("composing", "listing_dialogs") else 0)
        assert not s.telegram.drafts and not s.bot.sent


@pytest.mark.parametrize("change", [{"event_id": 999999}, {"chat_id": 11}, {"reply_to": 1}])
async def test_ingestor_refuses_a_draft_for_a_different_message(monkeypatch, sqlite_db, change):
    async with stage(monkeypatch) as s:
        payload = {"event_id": s.incoming.event_id, "chat_id": s.incoming.chat_id,
                   "reply_to": 2, "rule_id": s.rule.id, "text": "synthetic draft"}
        args = react_http.ReactDraft.model_validate(payload | change)
        with pytest.raises(Denied, match="rule_inactive"):
            await react_http.write_draft(s.telegram, args)
        assert not s.calls and not s.telegram.drafts
