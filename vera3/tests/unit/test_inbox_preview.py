"""Строка ленты Входящих: кто, где и текст вместо сырого заголовка ингестора."""
from __future__ import annotations

from dashboard.console.inbox.policy import preview

TELEGRAM = ("Author: @petya [counterparty]\nFrom: Пётр Иванов\nChat: Проект Альфа (supergroup)\n"
            "Date: 2026-12-16T10:00:00+00:00\nDirection: received\n---\nПривет, когда созвон?")


def row(content: str, source: str = "telegram", meta: dict | None = None, triage: dict | None = None) -> dict:
    return {"content": content, "source": source, "meta": meta or {}, "triage": triage}


def test_telegram_header_becomes_sender_chat_and_text():
    title, body = preview(row(TELEGRAM, meta={"chat_title": "Проект Альфа"}))
    assert title == "Пётр Иванов · Проект Альфа: Привет, когда созвон?"
    assert body == "Привет, когда созвон?"
    assert "Author:" not in title + body


def test_private_chat_does_not_repeat_the_counterparty():
    content = TELEGRAM.replace("Проект Альфа (supergroup)", "Пётр Иванов (private)")
    title, _ = preview(row(content))
    assert title == "Пётр Иванов: Привет, когда созвон?"


def test_triage_summary_keeps_the_sender():
    title, _ = preview(row(TELEGRAM, triage={"signals": [{"summary": "Просит назначить созвон"}]}))
    assert title == "Пётр Иванов · Проект Альфа: Просит назначить созвон"


def test_plain_event_without_header_and_empty_event():
    assert preview(row("Заметка  владельца", source="vera_memory")) == ("Заметка владельца", "Заметка  владельца")
    assert preview(row("", source="voice"))[0] == "Голос"
    title, body = preview(row("Author: @petya [counterparty]\nFrom: Пётр\n---\n"))
    assert (title, body) == ("Пётр", "")
