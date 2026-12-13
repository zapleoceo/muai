"""Алиасы человека → id отправителя, по которым считаются его сообщения."""
from __future__ import annotations

from vera_shared.graph.dedup_store import telegram_sender_ids


def _alias(source: str, identifier: str) -> dict[str, str]:
    return {"source": source, "identifier": identifier, "display_name": None}


def test_user_prefixed_telegram_alias_gives_the_bare_sender_id():
    assert telegram_sender_ids([_alias("telegram", "user:325037876")]) == ["325037876"]


def test_bare_and_negative_ids_are_kept():
    aliases = [_alias("telegram", "42"), _alias("telegram", "user:-7")]
    assert telegram_sender_ids(aliases) == ["42", "-7"]


def test_other_sources_usernames_and_chats_are_ignored():
    aliases = [
        _alias("gmail", "a@itstep.org"),
        _alias("slack", "user:U09FA7CDSPJ"),
        _alias("telegram", "chat:-100123"),
        _alias("telegram", "user:olga"),
    ]
    assert telegram_sender_ids(aliases) == []
