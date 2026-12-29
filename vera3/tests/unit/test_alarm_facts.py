"""Тревога владельцу говорит, от кого, о чём и в чём суть. Все сообщения придуманы."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_alarms
from bot_telegram.owner_mail_worker import deliver_due
from dashboard.console.studio_team import state as st
from vera_shared.db.engine import get_session
from vera_shared.inbox import alarm
from vera_shared.inbox.runtime_rapid import handover
from vera_shared.inbox.runtime_rapid.alarm_facts import HIDDEN, alarm_facts
from vera_shared.timeutil import utc_naive_now

THREAT = {"_dispatcher": {"reaction": "security_alert"}}


def _mail(content: str = "Кто-то вошёл в ваш аккаунт из Ханоя.\nЕсли это не вы, смените доступ.", **over):
    return {"id": 42, "source": "gmail", "account": None, "received_at": utc_naive_now(), "content": content,
            "meta": {"from": "Сервис Пример <notice@example.test>", "subject": "Новый вход в аккаунт"}, **over}


@pytest.mark.asyncio
async def test_the_alarm_is_clear_without_opening_the_pult(sqlite_db):
    async with get_session() as db:
        assert await handover.announce(db, _mail(), THREAT, "vera-inbox-42")
    send = AsyncMock(return_value=5)
    assert await office_alarms.post_alarm() and await deliver_due(send, utc_naive_now()) == 1
    html, plain = send.await_args.args
    assert plain.startswith("Тревога безопасности\nОт кого — Сервис Пример (notice@example.test)\n"
                            "Тема — Новый вход в аккаунт\nСуть — Кто-то вошёл в ваш аккаунт из Ханоя. Если это не вы")
    assert "Источник — Почта · Gmail" in plain and "Что сделать:" in plain and "#event:42" in plain
    assert "От кого" in html and "Диспетчер выделил" not in plain
    recorded = await st.find(alarm.KIND, "42")
    assert recorded["state"] == "mailed" and "Ханоя" not in str(recorded) and "example.test" not in str(recorded)


def test_the_summary_of_the_triage_is_the_gist():
    row = _mail(triage={"signals": [{"type": "event", "summary": "Вход в аккаунт с нового телефона"}]})
    assert alarm_facts(row)["gist"] == "Вход в аккаунт с нового телефона"


@pytest.mark.parametrize("text", ["Код подтверждения: 654321", "Your verification code is 654321", "пароль: Qw3rty!9"])
def test_codes_and_passwords_are_not_shown(text):
    found = alarm_facts(_mail(text))
    assert found["gist"] == HIDDEN and found["subject"] == "Новый вход в аккаунт"
    assert "654321" not in str(alarm_facts(_mail(text, meta={"subject": text}))) and "Qw3rty" not in str(found)


def test_links_cannot_be_pressed():
    gist = alarm_facts(_mail("Подтвердите на https://evil.example/x?a=1 или evil.example/login сейчас"))["gist"]
    assert gist == "Подтвердите на [ссылка] или [ссылка] сейчас"


def test_a_chat_message_names_the_person_and_the_group():
    row = {"id": 1, "source": "telegram", "content": "From: Анна\nChat: Дом (group)\n---\nПрорвало трубу",
           "meta": {"chat_title": "Дом"}}
    assert alarm_facts(row) == {"sender": "Анна, чат «Дом»", "gist": "Прорвало трубу"}


def test_an_empty_message_gives_no_empty_lines():
    assert alarm_facts({"id": 1, "source": "telegram", "content": None, "meta": None}) == {}
