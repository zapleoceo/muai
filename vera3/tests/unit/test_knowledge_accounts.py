"""Реестр источников слоя знаний: закрыт всё, что не подключено и не своё."""
from __future__ import annotations

import pytest
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.db.models_sources import (
    GmailAccountRow,
    InstagramSessionRow,
    SlackAuthRow,
    TelegramSessionRow,
    TrelloBoardRow,
)
from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.origins import personal_mark

PHONE = "+10000000000"


async def _connect(get_session) -> None:
    async with get_session() as s:
        s.add_all([
            GmailAccountRow(email="Me@Example.org", refresh_token_enc="x"),
            GmailAccountRow(email="off@example.org", refresh_token_enc="x", is_active=False),
            GmailAccountRow(email="stale@example.org", refresh_token_enc="x", needs_reauth=True),
            GmailAccountRow(email="work@itstep.org", refresh_token_enc="x"),
            TelegramSessionRow(phone=PHONE, session_string_enc="x"),
            TelegramSessionRow(phone="+19999999999", session_string_enc="x"),
            InstagramSessionRow(username="me", session_json_enc="x"),
            SlackAuthRow(team_id="T", team_name="Team", username="me", token_enc="x"),
            TrelloBoardRow(board_id="Board1", name="on"),
            TrelloBoardRow(board_id="Board2", name="off", is_active=False),
            ProjectMembershipRow(project="itstep", kind="account", key="Team/%", source="test"),
        ])


@pytest.mark.asyncio
async def test_only_connected_and_own_sources_are_open(sqlite_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_PHONE", PHONE)
    await _connect(sqlite_db)
    accounts = await load_accounts()
    opened = [("gmail", "me@example.org"), ("telegram", "userbot"), ("telegram", None), ("instagram", "me"),
              ("slack", "Team/me"), ("trello", "Board1"), ("vera_chat", "chat:1"), ("voice", "laptop"),
              ("claude", None)]
    closed = [("gmail", "off@example.org"), ("gmail", "stale@example.org"), ("gmail", "new@example.org"),
              ("gmail", None), ("telegram", "tg:0123456789abcdef"), ("instagram", "other"),
              ("slack", "Other/me"), ("trello", "Board2"),
              ("trello", "Board3"), ("trello", "me"), ("trello", ""), ("whatsapp", "1"), ("unheard_of", None)]
    assert [pair for pair in opened if not accounts.is_open(*pair)] == []
    assert [pair for pair in closed if accounts.is_open(*pair)] == []
    pairs = [("gmail", "work@itstep.org"), ("slack", "Team/me"), ("gmail", "me@example.org")]
    assert [accounts.registry(pairs)[pair].contour for pair in pairs] == ["itstep", "itstep", None]
    assert "example.org" not in repr(accounts)


@pytest.mark.asyncio
async def test_nothing_connected_leaves_only_own_sources(sqlite_db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_PHONE", "")
    accounts = await load_accounts()
    assert not any(accounts.is_open(source, "userbot") for source in ("telegram", "gmail", "trello", "slack"))
    assert accounts.is_open("manual", None)


@pytest.mark.parametrize(("project", "mark", "personal"), [
    ("itstep", None, None), ("itstep", False, False), ("itstep", True, True),
    ("family", False, True), ("personal", None, True), (None, None, None), (None, False, False)])
def test_only_a_cleared_mark_opens_work(project, mark, personal):
    assert personal_mark(project, mark) is personal
