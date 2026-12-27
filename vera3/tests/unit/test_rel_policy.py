"""vera_shared.graph.rel_policy — звать ли rel-extract, решается без LLM.

Замер 2026-09-13: ~855 вызовов в неделю, ноль связей с 2026-09-04; на
реальных событиях модели честно отвечали []. Гейт обязан резать новости,
уведомления систем и транскрипты ассистентов, но пропускать переписку, где
об отношениях действительно говорят.
"""
from __future__ import annotations

import pytest
from vera_shared.graph.rel_policy import (
    SKIP_CHANNEL,
    SKIP_MACHINE_SENDER,
    SKIP_NO_MARKER,
    SKIP_NO_PARTICIPATION,
    SKIP_OPEN_CHAT,
    SKIP_SHORT,
    SKIP_SOURCE,
    has_relation_marker,
    is_machine_sender,
    is_open_chat_title,
    rel_extract_skip_reason,
    should_extract_relations,
)
from vera_shared.ingest.envelope import message_body

REL_TEXT = "Моя жена Оля с весны работает в IT STEP менеджером"


def _wrap(chat: str, text: str) -> str:
    return f"Author: @x [counterparty]\nFrom: X\nChat: {chat} (user)\n---\n{text}"


class TestChats:
    def test_channel_posts_never_feed_the_graph(self):
        """Инцидент 2026-08-06: из рекламы SUP-тура в канале родилось
        `Дима -[client_of]-> T2T`, хотя имени в тексте не было вовсе."""
        assert rel_extract_skip_reason(
            "telegram", {"chat_kind": "channel"}, REL_TEXT) == SKIP_CHANNEL

    def test_group_without_participation(self):
        assert rel_extract_skip_reason(
            "telegram", {"chat_kind": "group", "owner_participates": False},
            REL_TEXT) == SKIP_NO_PARTICIPATION

    @pytest.mark.parametrize("meta", [
        {"chat_kind": "group", "owner_participates": True},
        {"chat_kind": "group", "owner_participates": True, "chat_title": "Веранда команда"},
        {"chat_kind": "group", "direction": "sent"},   # легаси, но писал сам владелец
        {"chat_kind": "private"},
        {},
        None,
    ])
    def test_real_correspondence_passes(self, meta):
        assert should_extract_relations("telegram", meta, REL_TEXT) is True

    def test_legacy_group_without_participation_field_is_skipped(self):
        """Легаси-событие группы без поля участия и не от владельца — чужая
        публичная болтовня: из таких чатов набралось 320 связей между посторонними."""
        for meta in ({"chat_kind": "group"},
                     {"chat_kind": "group", "direction": "received"}):
            assert rel_extract_skip_reason("telegram", meta, REL_TEXT) == SKIP_NO_PARTICIPATION

    @pytest.mark.parametrize("title", [
        "Новости Нячанга", "Kyiv News Chat", "Барахолка Бали", "Объявления города",
        "Чат города Харьков", "Жители дома 5",
    ])
    def test_confirmed_public_news_and_city_chat_is_skipped(self, title):
        meta = {"chat_kind": "group", "owner_participates": True, "chat_title": title,
                "chat_username": "public_handle"}
        assert is_open_chat_title(title) is True
        assert rel_extract_skip_reason("telegram", meta, REL_TEXT) == SKIP_OPEN_CHAT

    @pytest.mark.parametrize("access", [{"chat_access": "public"}, {"is_public": True}])
    def test_access_flag_confirms_public_chat(self, access):
        meta = {"chat_kind": "group", "owner_participates": True,
                "chat_title": "Новости Нячанга", **access}
        assert rel_extract_skip_reason("telegram", meta, REL_TEXT) == SKIP_OPEN_CHAT

    @pytest.mark.parametrize("title", ["Новости команды", "Team news", "Жители дома 5"])
    def test_title_alone_does_not_prove_open_chat(self, title):
        """Внутренняя группа «Новости команды» с владельцем проходит: проверит rel_cues."""
        meta = {"chat_kind": "group", "owner_participates": True, "chat_title": title}
        assert rel_extract_skip_reason("telegram", meta, REL_TEXT) is None

    @pytest.mark.parametrize("title", ["Веранда сотрудники", "Семья", "Residence team", None, ""])
    def test_working_and_family_chat_titles_are_not_open(self, title):
        assert is_open_chat_title(title) is False


class TestSources:
    @pytest.mark.parametrize("source", ["claude_chat", "vera_chat"])
    def test_assistant_transcripts_are_skipped(self, source):
        assert rel_extract_skip_reason(source, {}, REL_TEXT) == SKIP_SOURCE

    @pytest.mark.parametrize("source", ["voice", "slack", "vera_memory", "manual"])
    def test_personal_sources_pass(self, source):
        assert rel_extract_skip_reason(source, None, REL_TEXT) is None


class TestMachineSender:
    @pytest.mark.parametrize("meta", [
        {"from": '"Olga Smyachko (JIRA)" <jira@itstep.atlassian.net>'},
        {"from": "Viktor <jira@itstep.atlassian.net>"},
        {"from": "Anthropic <no-reply-x@mail.anthropic.com>"},
        {"from": "Google Calendar <calendar-notification@google.com>"},
        {"sender_username": "autopay_telebot"},
        {"is_bot": True},
    ])
    def test_systems_are_machine_senders(self, meta):
        assert is_machine_sender(meta) is True
        assert rel_extract_skip_reason("gmail", meta, REL_TEXT) == SKIP_MACHINE_SENDER

    @pytest.mark.parametrize("meta", [
        {"from": "Ruslan Ivanov <ivanov_r@corp.example>"},
        {"sender_username": "owner_account"},
        {"from": ""},
        {},
        None,
    ])
    def test_people_are_not(self, meta):
        assert is_machine_sender(meta) is False


class TestText:
    def test_short_message_after_header_is_skipped(self):
        """Длина считается по телу: шапка ингестора сама по себе длиннее 30."""
        assert rel_extract_skip_reason(
            "telegram", {}, _wrap("Оля", "ок, жена")) == SKIP_SHORT

    def test_marker_in_header_does_not_count(self):
        """Название чата «Веранда сотрудники» делало «сотрудником» каждого."""
        body = _wrap("Веранда сотрудники", "Киев под атакой БПЛА, все в укрытия")
        assert rel_extract_skip_reason("telegram", {}, body) == SKIP_NO_MARKER

    def test_marker_in_body_passes(self):
        assert rel_extract_skip_reason("telegram", {}, _wrap("Оля", REL_TEXT)) is None

    @pytest.mark.parametrize("text", [
        "Игорь работает в Sintegrum", "мой начальник уехал", "з дружиною",
        "вона працює в IT STEP", "she works at Google", "my wife said",
        "suami saya bekerja di Jakarta", "ЗП Оля 500 000", "мой друг Паша",
        # ревью 13.09: вступление в команду гейт раньше отсекал
        "Ruslan joined our team", "Олег присоединился к команде",
        "dia bergabung dengan tim kami",
    ])
    def test_markers_found(self, text):
        assert has_relation_marker(text) is True

    @pytest.mark.parametrize("text", [
        "С завтрашнего дня по трекеру", "другой вариант", "обработка заказа",
        "Киев под атакой БПЛА", "", None,
    ])
    def test_non_markers(self, text):
        assert has_relation_marker(text) is False


def test_message_body_strips_header():
    assert message_body("Author: x\n---\nтело") == "тело"
    assert message_body("без шапки") == "без шапки"
    assert message_body(None) == ""
