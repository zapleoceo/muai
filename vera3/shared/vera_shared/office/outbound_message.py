"""Данные исходящего сообщения: шаги журнала, участники, сообщение и его отпечаток.

Журнал — `outbound_journal.py`, допуск и слова владельца — `outbound_owner.py`, шаги — `outbound.py`.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from vera_shared.text_limits import MAX_TEXT_CHARS

KIND = "metadata_updated"
DUET, DOT = "claude-duet", "dot"
CHECKERS = (DUET, DOT)
CHECK_LIFE = timedelta(hours=24)
PREPARED, CHECKED, REFUSED, STARTED = "prepared", "checked", "refused", "started"
SENT, FAILED, UNKNOWN = "sent", "failed", "unknown"
OUTCOMES = (SENT, FAILED, UNKNOWN)
MAX_LABEL, MAX_NOTE = 60, MAX_TEXT_CHARS
ZALO, WHATSAPP = "zalo", "whatsapp"
#: Отправляет сам сервер на шаге start, поэтому у заявки есть request_id.
SERVER_SENT = (ZALO, WHATSAPP)
CHANNELS = {"telegram": "Telegram", "zalo": "Zalo", "whatsapp": "WhatsApp", "email": "почта", "calendar": "календарь", "other": "другой канал"}


class SendRefused(RuntimeError):
    """Шаг отправки не принят; текст — код причины без содержания сообщения."""


@dataclass(frozen=True)
class Actor:
    """Учётка dot общая у нескольких исполнителей: проверяет только сессия DOT.

    Имя сессии исполнитель выбирает сам, поэтому письмо с учёток dot и codex DOT не проверяет.
    """
    agent: str
    session: str | None = None

    @property
    def name(self) -> str:
        if self.agent == DUET:
            return DUET
        if (self.session or "").casefold() == DOT and self.agent in ("dot", "codex"):
            return DOT
        return f"{self.agent}/{self.session or '-'}"


@dataclass(frozen=True)
class Message:
    """Ключ сообщения в карточке, хэш получателя и текста, канал и короткое имя получателя."""
    key: str
    digest: str
    channel: str
    to: str
    owner_only: bool = False  # проверки агента мало: бот, обход хаба, деньги или доступы
    request_id: str | None = None  # только Zalo и WhatsApp: ключ повтора одной заявки, не полномочие
    fingerprint: str | None = None  # только с request_id: точный получатель и текст, с пробелами


@dataclass(frozen=True)
class Card:
    room: str
    task_id: str
    send: dict[str, Any]


def coordinator(agent: str) -> Actor:
    """DOT или Claude Duet, за которого поручился MCP-хаб."""
    return Actor(agent, "DOT" if agent == DOT else None)


def message_digest(channel: str, recipient: str, text: str) -> str:
    """Одинаков во всех карточках: иначе повтор под другой карточкой не виден."""
    raw = json.dumps([channel, recipient.strip().casefold(), text.strip()],
                     ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def request_fingerprint(channel: str, recipient: str, text: str) -> str:
    """Отпечаток заявки с request_id: текст ровно как уйдёт, крайние пробелы и регистр значимы.

    Только для привязки request_id. Прежний `message_digest` нормализован и остаётся ключом
    сообщения, защиты от неизвестного исхода и признаком риска.
    """
    raw = json.dumps([channel, recipient.strip(), text], ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def telegram_link(chat_id: int, message_id: int | None) -> str | None:
    """Постоянная ссылка есть только у каналов и супергрупп."""
    if message_id is None or chat_id > -10**12:
        return None
    return f"https://t.me/c/{-chat_id - 10**12}/{message_id}"
