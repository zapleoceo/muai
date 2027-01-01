"""Переключатели комнаты агентов, доступа по OAuth и связи с Дуэтом."""
from __future__ import annotations

from vera_shared.flags.office import OFFICE
from vera_shared.flags.spec import Flag

_MCP = ("mcp",)

FLAGS = (
    Flag("ROOM_NAMES", "text", "main", "Комнаты, открытые токенам комнаты", _MCP),
    Flag("ROOM_SOURCE_KINDS", "text", "", "Род автора статических токенов, `имя:род`", _MCP),
    Flag("ROOM_OAUTH_ENABLED", "toggle", "off", "Вход агентов по OAuth",
         ("mcp", "dashboard", "bot-telegram", "ingestor-telegram")),
    Flag("ROOM_OAUTH_ACTORS", "text", "dot", "Кому владелец может выдать комнату", _MCP),
    Flag("ROOM_OAUTH_REDIRECT_HOSTS", "text", "chatgpt.com", "Допустимые хосты возврата OAuth", _MCP,
         deployed="chatgpt.com,claude.ai"),
    Flag("MEMORY_OAUTH_ACTORS", "text", "", "Кому владелец может выдать личную память; пусто — никому", _MCP),
    Flag("OAUTH_PUBLIC_CLIENT_HOSTS", "text", "claude.ai,chatgpt.com", "Хосты клиентов без секрета", _MCP),
    Flag("ROOM_RULES_REQUIRED_ACTORS", "text", "", "Кто обязан подтвердить памятку; `*` — все", _MCP),
    Flag("ROOM_ROOT_SEAT", "text", "",
         "Входы хаба, возвращающие сессии с правами без handle: `агент:учётка:сессия` для отдельного "
         "хранителя, `агент:учётка:сессия@семейство` для штатного входа DOT и Duet; пусто — выключено", _MCP),
    Flag("ROOM_ATTEST_ENABLED", "toggle", "off", "Подтверждение ответа владельца по голосовой просьбе", _MCP),
    Flag("ROOM_ATTEST_ACTORS", "text", "dot", "Кто может подтверждать ответ владельца", _MCP),
    Flag("ROOM_METADATA_ENABLED", "toggle", "off", "Правка ответственного и следующего шага без аренды", _MCP),
    Flag("ROOM_LEASE_INSTANCE_REQUIRED", "text", "", "Кому нельзя брать карточки без instance", OFFICE),
    Flag("VOICE_HELP_ROOM", "text", "main", "Комната карточек голосовых просьб", OFFICE),
    Flag("PULT_MCP_CLIENTS", "text", "", "Кому открыт Пульт через MCP; пусто — никому", ("dashboard", "mcp")),
    Flag("MCP_EVENTS_DELIVERY", "toggle", "on", "Доставка событий подписчикам MCP", _MCP),
    Flag("TELEGRAM_DUET_SETUP", "toggle", "off", "Регистрация клиента Telegram для Дуэта", _MCP),
)
