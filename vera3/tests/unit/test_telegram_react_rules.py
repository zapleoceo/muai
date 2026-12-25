"""Reaction rules: owner-only management over Claude Duet, pure matching, text-free journal."""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from telegram_duet_support import connect, register, rpc, synthetic_app
from vera_shared import telegram_duet as duet
from vera_shared.db import react_log, react_rules
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.owner_mail.box import Letter
from vera_shared.owner_mail.policy import Topic
from vera_shared.telegram_react.match import (
    incoming_from_event,
    marked_chat_id,
    match,
    stored_chat_ids,
)

MIGRATION = Path(__file__).parents[2] / "infra" / "migrations" / "082_telegram_react.sql"
SECRET_WORDS = "synthetic private instruction"


def rule(rule_id=1, **overrides):
    base = {"name": "r", "enabled": True, "priority": 100, "chat_ids": None, "sender_ids": None,
            "chat_kinds": None, "keywords": None, "weekdays": None, "hour_from": None,
            "hour_to": None, "tz": "Asia/Ho_Chi_Minh", "action": "notify",
            "digest_minutes": None, "instructions": None, "allow_llm": False}
    base.update(overrides)
    for key in ("chat_ids", "sender_ids", "chat_kinds", "keywords", "weekdays"):
        base[key] = tuple(base[key]) if base[key] else None
    return react_rules.Rule(id=rule_id, **base)


def event(direction="received", source="telegram", text="Hello URGENT", chat_id=-5,
          kind="private", at=datetime(2026, 12, 14, 3, 0)):  # 10:00 in Ho Chi Minh, Monday
    return SimpleNamespace(id=7, source=source, occurred_at=at,
                           content_text=f"Author: x [counterparty]\nFrom: X\n---\n{text}",
                           metadata_={"direction": direction, "chat_id": chat_id, "chat_kind": kind,
                                      "chat_title": "T", "sender_id": 9, "author_label": "@x"})


def test_only_received_telegram_messages_are_considered():
    assert incoming_from_event(event(direction="sent")) is None
    assert incoming_from_event(event(source="gmail")) is None
    item = incoming_from_event(event())
    assert item.text == "Hello URGENT" and item.chat_id == -5 and item.sender_name == "@x"


def test_no_rules_means_silence_and_first_priority_wins():
    item = incoming_from_event(event())
    assert match([], item) is None
    chosen = match([rule(2, priority=50, action="digest"), rule(1, priority=10, enabled=False),
                    rule(3, priority=60)], item)
    assert chosen.id == 2


@pytest.mark.parametrize(("overrides", "hit"), [
    ({"chat_ids": [-5]}, True), ({"chat_ids": [-6]}, False),
    ({"sender_ids": [8]}, False), ({"chat_kinds": ["group"]}, False),
    ({"keywords": ["urgent"]}, True), ({"keywords": ["invoice"]}, False),
    ({"weekdays": [0]}, True), ({"weekdays": [5, 6]}, False),
    ({"hour_from": 9, "hour_to": 11}, True), ({"hour_from": 11, "hour_to": 9}, False),
    ({"hour_from": 22, "hour_to": 11}, True),
    ({"hour_from": 9, "hour_to": 11, "tz": "UTC"}, False),
])
def test_filters_and_local_time_window(overrides, hit):
    assert (match([rule(**overrides)], incoming_from_event(event())) is not None) is hit


@pytest.mark.asyncio
async def test_repository_validates_and_round_trips(sqlite_db):
    for bad in [{"action": "send"}, {"action": "notify", "tz": "Mars/Base"},
                {"action": "digest", "digest_minutes": 5}, {"action": "notify", "weekdays": [7]},
                {"action": "notify", "name": " "}]:
        with pytest.raises(react_rules.RuleInvalid):
            await react_rules.set_rule(**{"name": "n", **bad})
    made = await react_rules.set_rule(name="n", action="notify", keywords=[" Urgent "])
    assert made.keywords == ("urgent",) and made.tz == "Asia/Ho_Chi_Minh"
    changed = await react_rules.set_rule(made.id, name="n2", action="none", enabled=False)
    assert changed.name == "n2" and changed.keywords is None
    assert await react_rules.enabled_rules() == []
    with pytest.raises(LookupError):
        await react_rules.set_rule(999, name="x", action="none")
    assert await react_rules.delete_rule(made.id) and not await react_rules.delete_rule(made.id)


@pytest.mark.asyncio
async def test_journal_is_once_per_event_and_cursor_starts_at_newest(sqlite_db):
    async with get_session() as db:
        db.add(EventRow(source="telegram", source_event_id="tg:1:1", content_text="old",
                        occurred_at=datetime(2026, 12, 1)))
    assert await react_log.cursor() is None
    newest = await react_log.start_at_newest()
    assert newest >= 1 and await react_log.cursor() == newest
    await react_log.advance(newest - 1)
    assert await react_log.cursor() == newest
    assert await react_log.record(newest, None, "none", "silent")
    assert not await react_log.record(newest, 3, "notify", "sent")
    assert await react_log.already_handled(newest)


@pytest.mark.asyncio
async def test_rules_tools_need_the_rules_scope_and_audit_without_words(monkeypatch, sqlite_db):
    async with synthetic_app(monkeypatch) as client:
        client_id = await register(client)
        monkeypatch.setenv("TELEGRAM_DUET_CLIENT_ID", client_id)
        plain = (await connect(client, client_id))["access_token"]
        refused = (await rpc(client, duet.PATH, plain, "tools/call", name="telegram_rules_list",
                             arguments={})).json()["result"]
        assert refused["isError"] and "telegram:rules" in json.dumps(refused)
        token = (await connect(client, client_id, rules=True))["access_token"]

        async def call(tool, **arguments):
            result = (await rpc(client, duet.PATH, token, "tools/call", name=tool,
                                arguments=arguments)).json()["result"]
            assert not result.get("isError"), result
            return result["structuredContent"]

        made = (await call("telegram_rule_set", name="boss", action="notify", chat_kinds=["private"],
                           instructions=SECRET_WORDS))["rule"]
        assert (await call("telegram_rules_list"))["rules"] == [made]
        bad = (await rpc(client, duet.PATH, token, "tools/call", name="telegram_rule_set",
                         arguments={"name": "x", "action": "notify", "tz": "Nowhere/Here"})).json()
        assert bad["result"]["isError"]
        assert (await call("telegram_rule_delete", rule_id=made["id"]))["deleted"] is True
    async with get_session() as db:
        rows = (await db.scalars(select(McpAuditRow).where(
            McpAuditRow.target_kind == "telegram_react"))).all()
    assert [(r.tool, r.target_id) for r in rows] == [("rule_set", made["id"]), ("rule_delete", made["id"])]
    assert SECRET_WORDS not in json.dumps([[r.args, r.after] for r in rows])


def test_migration_keeps_tables_from_the_read_only_role():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "REVOKE ALL ON telegram_react_rules, telegram_react_log, telegram_react_cursor" in sql
    assert not re.search(r"^\s*GRANT\b", sql, re.MULTILINE)


@pytest.mark.parametrize(("meta", "marked"), [
    ({"chat_id": 12345678, "chat_type": "user"}, 12345678),
    ({"chat_id": 12345678, "chat_type": "chat"}, -12345678),
    ({"chat_id": 12345678, "chat_type": "channel"}, -1000012345678),
    ({"chat_id": -1000012345678, "chat_kind": "group"}, -1000012345678),
    ({"chat_id": 12345678, "chat_kind": "private"}, 12345678),
    ({"chat_id": 12345678, "chat_kind": "group"}, None),
    ({"chat_id": True, "chat_type": "user"}, None),
])
def test_one_marked_id_per_chat_whatever_path_stored_it(meta, marked):
    assert marked_chat_id(meta) == marked


def test_raw_channel_id_never_lands_on_a_user_with_the_same_number():
    live = incoming_from_event(event(chat_id=12345678, kind="group"))
    assert live is None
    item = event(chat_id=12345678, kind="group")
    item.metadata_["chat_type"] = "channel"
    assert incoming_from_event(item).chat_id == -1000012345678
    assert match([rule(chat_ids=[12345678])], incoming_from_event(item)) is None
    assert stored_chat_ids(-1000012345678) == ("-1000012345678", "12345678")
    assert stored_chat_ids(-12345678) == ("-12345678", "12345678")
    assert stored_chat_ids(12345678) == ("12345678",)


@pytest.mark.asyncio
async def test_owner_is_told_when_a_rule_starts_or_rescopes_feeding_chats_to_a_model(sqlite_db):
    quiet = await react_rules.set_rule(name="n", action="draft")
    assert await react_rules.llm_notices_due() == []
    fed = await react_rules.set_rule(quiet.id, name="n", action="draft", allow_llm=True,
                                     chat_kinds=["private"])
    assert [r.id for r in await react_rules.llm_notices_due()] == [fed.id]
    await react_rules.llm_notice_posted(fed.id, Letter("react-llm:1", Topic.RULE_CHANGED, "text"))
    await react_rules.set_rule(fed.id, name="renamed", action="draft", allow_llm=True,
                               chat_kinds=["private"])
    assert await react_rules.llm_notices_due() == []
    await react_rules.set_rule(fed.id, name="renamed", action="draft", allow_llm=True)
    assert [r.id for r in await react_rules.llm_notices_due()] == [fed.id]
    born = await react_rules.set_rule(name="new", action="draft", allow_llm=True)
    assert {r.id for r in await react_rules.llm_notices_due()} == {fed.id, born.id}


@pytest.mark.asyncio
async def test_count_since_can_count_only_what_was_done(sqlite_db):
    for event_id, outcome in [(1, "claimed"), (2, "draft_saved"), (3, "rate_limited")]:
        assert await react_log.record(event_id, 1, "draft", outcome)
    hour_ago = datetime(2000, 1, 1)
    assert await react_log.count_since("draft", hour_ago) == 3
    assert await react_log.count_since("draft", hour_ago, ("draft_saved",)) == 1
