"""Every personal notice of the bot says what happened and what to do (or that nothing is needed).

Synthetic data only: nothing is sent, the texts are built the way the senders build them.
"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timedelta
from html import unescape
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from bot_telegram import (
    duet_approval,
    office_alarms,
    office_closures,
    office_questions,
    office_waiting,
    react_draft,
    react_llm_notice,
    react_notify,
    voice_texts,
)
from vera_shared.db.duet_pending import Pending
from vera_shared.db.models_voice import VoiceCommandRow
from vera_shared.inbox.alarm import Alarm
from vera_shared.office.waiting_cards import WaitingCard
from vera_shared.room.office_closures import Card
from vera_shared.telegram_react.match import Incoming

NOW = datetime(2026, 12, 28, 12, 0)
#: The owner must find either a concrete step or the plain statement that no step is needed.
WHAT_TO_DO = re.compile(r"Что сделать|Действий (?:от вас )?не требуется|Действий не нужно")
RULE = SimpleNamespace(id=3, name="Семья", enabled=True, chat_ids=[], chat_kinds=[], sender_ids=[], keywords=[])


def _visible(html: str) -> str:
    return unescape(re.sub(r"<[^>]+>", "", html))


def _incoming() -> Incoming:
    return Incoming(**({name: None for name in Incoming.__dataclass_fields__}
                       | {"event_id": 9, "chat_id": 1, "chat_title": "Анна", "sender_name": "Анна",
                          "text": "Привет"}))


@pytest.mark.parametrize("login", [True, False])
def test_security_alarm_keeps_its_title_and_gives_event_step_and_link(login):
    html, plain = office_alarms._message(Alarm(5, "Банк: вход с нового устройства", "card", login, "Москва"))
    for text in (_visible(html), plain):
        assert text.startswith("Тревога безопасности\nЧто произошло — Банк: вход с нового устройства")
        assert "Москва" in text and "Что сделать" in text and "проверьте доступ" in text
        assert "Карточка Офиса" in text and "DOT и Claude Duet" not in text
    assert "#event:5" in html and "#event:5" in plain
    assert ("«это я»" in plain) is login


def test_urgent_message_is_not_called_a_threat_and_says_what_to_do():
    html, plain = office_alarms._message(Alarm(6, "Telegram", None, urgent=True))
    for text in (_visible(html), plain):
        assert text.startswith("Срочное сообщение\nИсточник — Telegram")
        assert "Что сделать: проверьте исходное сообщение" in text and "Угрозы безопасности здесь нет" not in text
        assert "Тревога" not in text and "закройте доступ" not in text
    assert "#event:6" in html


def test_finished_order_is_calm_and_needs_nothing():
    html = office_closures.done_html(Card("t1", "Счёт оплачен"))
    text = _visible(html)
    assert text.startswith("Ваше поручение выполнено\n") and "Счёт оплачен" in text
    assert "Действий от вас не требуется" in text and "#task:main:t1" in html
    assert "Срочно" not in text and "Тревога" not in text


@pytest.mark.parametrize("kind, step", [("blocked", "проверьте причину"),
                                        ("cancelled", "уточните дальнейший шаг")])
def test_stopped_order_names_reason_place_and_step(kind, step):
    html = office_closures.failed_html(Card("t2", "Оплатить счёт", "Не получен документ"), kind)
    text = _visible(html)
    assert "Оплатить счёт" in text and "Причина: Не получен документ" in text
    assert "Что сделать" in text and step in text and "#task:main:t2" in html


def test_closed_digest_says_nothing_is_needed():
    html = office_closures.digest_html([Card("a", "Письма"), Card("b", "Отчёт")])
    assert "Закрытые задачи: 2 — действий не требуется" in _visible(html).splitlines()[0]
    assert html.count("https://my.zapleo.com/#task:main:") == 2


def test_waiting_list_gives_a_step_and_a_link_per_card():
    cards = [WaitingCard("a", 1, "Финансы: кошелёк", False, NOW - timedelta(hours=7), None)]
    html, plain = office_waiting._message(cards, "main", NOW)
    assert "Никто не берёт задачи Офиса: 1" in plain and "ждёт" in plain
    assert "Офис продолжает искать исполнителя" in plain and "#task:main:a" in html
    assert "откройте Claude" not in plain


def test_expired_approval_says_nothing_was_sent_and_nothing_is_needed():
    item = Pending(id="p", client_id="c", grant_family="f", chat_id=5, chat_title="Анна", reply_to=None, text=None,
                   payload_hash="", status="expired", expires_at=NOW, notice_message_id=3, message_id=None, created_at=NOW)
    text = _visible(duet_approval.expired_html(item))
    assert "не отправлено" in text and "Кому — Анна" in text and "Действий не требуется" in text
    assert "подготовить его снова" in text
    unclear = _visible(duet_approval.expired_html(replace(item, status="unknown")))
    assert "Не знаю, ушло ли" in unclear and "Кому — Анна" in unclear and "проверь этот чат" in unclear


def test_stopped_order_without_a_reason_says_so():
    assert "Причину исполнитель не записал" in _visible(office_closures.failed_html(Card("t", "Оплатить счёт"), "blocked"))


@pytest.mark.parametrize("source, words, shown", [
    ({}, "Купи билеты", True), ({"app": "IT STEP CRM"}, "Купи билеты", False), ({}, "Проверь IT STEP", False)])
def test_voice_notice_names_the_request_unless_it_may_be_work(source, words, shown):
    row = VoiceCommandRow(command_id="v", instruction=words, confidence=1.0, source=source)
    with patch.object(voice_texts, "source_trusted", return_value=True):
        assert (words in voice_texts.request_line(row)) is shown
    with patch.object(voice_texts, "source_trusted", return_value=False):
        assert voice_texts.request_line(row) == ""


def test_urgent_private_notice_hides_a_code():
    html = react_notify.urgent_html(replace(_incoming(), text="Срочно! Код входа 483920"), None)
    assert "483920" not in html and "текст не показан" in html


def test_rule_notice_for_new_messages_has_a_link_and_no_false_alarm():
    html = react_notify.notice_html(_incoming(), RULE)
    text = _visible(html)
    assert text.startswith("Новое сообщение по правилу «Семья»") and "Привет" in text
    assert WHAT_TO_DO.search(text) and "#event:9" in html
    assert "Срочно" not in text and "Тревога" not in text


def test_digest_of_new_messages_needs_nothing_and_links_the_inbox():
    html = react_notify.digest_html(RULE, [_incoming()])
    assert "Действий не требуется" in _visible(html) and "https://my.zapleo.com/#inbox" in html


def test_limit_note_is_a_calm_statement_with_a_place_to_read():
    assert WHAT_TO_DO.search(react_notify.LIMIT_NOTE) and "https://my.zapleo.com/#inbox" in react_notify.LIMIT_NOTE


def test_urgent_private_notice_is_unchanged_and_still_recognised_by_the_inbox():
    heading, _, rest = _visible(react_notify.urgent_html(_incoming(), None)).partition("\n")
    assert heading == "Срочное личное сообщение" and rest.startswith("От кого — Анна\n")
    assert "\nВариант ответа\n" in rest and rest.endswith("\nСобеседнику ничего не отправлено.")
    assert "#event:9" in react_notify.urgent_html(_incoming(), None)


def test_llm_rule_notice_separates_own_change_from_a_foreign_one():
    text = _visible(react_llm_notice.llm_notice_html(RULE))
    assert "отдаёт тексты чатов модели" in text and "Если это ваше изменение, действий не требуется" in text
    assert "отключите доступ модели к текстам" in text and "allow_llm" not in text


def test_llm_rule_notice_names_chat_kinds_in_plain_words():
    rule = SimpleNamespace(**{**vars(RULE), "chat_kinds": ("private", "group", "channel")})
    text = _visible(react_llm_notice.llm_notice_html(rule))
    assert "виды чатов: личные, группы, каналы" in text
    assert not any(raw in text for raw in ("private", "group", "channel"))


@pytest.mark.asyncio
@pytest.mark.parametrize("status, expected", [(409, "проверь чат"), (None, "отправь сообщение сам")])
async def test_refused_send_after_the_button_says_what_to_do(monkeypatch, status, expected):
    monkeypatch.setenv("DUET_APPROVAL_SECRET", "synthetic" if status else "")
    transport = httpx.MockTransport(lambda request: httpx.Response(status or 200))
    client = httpx.AsyncClient
    monkeypatch.setattr(duet_approval.httpx, "AsyncClient",
                        lambda **kwargs: client(transport=transport, **kwargs))
    text = await duet_approval.call_userbot("synthetic-id")
    assert text.startswith("Не отправлено") and expected in text and WHAT_TO_DO.search(text)
    assert "DUET_" not in text and "HTTP" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 504])
async def test_server_error_after_the_button_never_claims_nothing_was_sent(monkeypatch, status):
    monkeypatch.setenv("DUET_APPROVAL_SECRET", "synthetic")
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    client = httpx.AsyncClient
    monkeypatch.setattr(duet_approval.httpx, "AsyncClient",
                        lambda **kwargs: client(transport=transport, **kwargs))
    text = await duet_approval.call_userbot("synthetic-id")
    assert text.startswith("Результат неизвестен") and "проверь чат" in text


@pytest.mark.parametrize("headline, action, expected", [
    ("Черновик в чате Анна не сохранён", None, "если нужен ответ, откройте сообщение"),
    ("Черновик в чате Анна готов", "Что сделать: откройте чат, проверьте черновик", "проверьте черновик"),
    ("В чате Анна уже есть твой черновик", "Действий не требуется: ваш черновик не тронут", "не тронут")])
def test_draft_notices_always_have_a_step_and_a_link(headline, action, expected):
    html = react_draft.notice_html(_incoming(), RULE, headline, **({"action": action} if action else {}))
    assert expected in _visible(html) and WHAT_TO_DO.search(_visible(html)) and "#event:9" in html


def test_long_owner_question_keeps_the_choices_and_explicit_detail_link():
    question = "Выбрать вариант А? " + "Условие выбора. " * 35 + "Или вариант Б?"
    text = office_questions._body(SimpleNamespace(qid=51, task_id="t", question=question), "Обновить кабинет")
    assert "Выбрать вариант А?" in text and "Или вариант Б?" in text
    assert "подробности в карточке" in text and "Ответьте на это сообщение." in text
