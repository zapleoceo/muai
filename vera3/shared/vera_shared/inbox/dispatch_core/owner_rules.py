"""Правила владельца для диспетчера (T1, решение после v4): текст, который владелец правит сам.

Порядок тот же, что у действующего диспетчера пульта (`console/inbox/dispatch.py::owner_rules`):
поле экрана (`console_studio_items` kind=inbox, id=rules) → `INBOX_OWNER_RULES` → правило по
умолчанию (текст совпадает побайтно). Отличия описаны в docs/server-dispatcher.md: между экраном
и env читается ключ T1 `console_prefs['dispatcher.rules']` (его пока никто не пишет), пустой
текст на экране не отменяет правила, текст режется до MAX_CHARS. Читаются заново на каждое
решение: правка владельца действует без выката.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsolePrefRow, ConsoleStudioItemRow
from vera_shared.text_limits import MAX_TEXT_CHARS

PREFS_KEY = "dispatcher.rules"
DEFAULT_RULES = "Разбери входящее по правилам его проекта в пределах своих полномочий."
MAX_CHARS = MAX_TEXT_CHARS


@dataclass(frozen=True)
class OwnerRules:
    text: str
    version: str
    origin: str


def _text(value: Any) -> tuple[str, str | None] | None:
    if isinstance(value, str) and value.strip():
        return value.strip()[:MAX_CHARS], None
    if isinstance(value, dict) and isinstance(value.get("text"), str) and value["text"].strip():
        version = value.get("version")
        return value["text"].strip()[:MAX_CHARS], str(version) if version is not None else None
    return None


def _rules(text: str, version: str | None, origin: str) -> OwnerRules:
    digest = hashlib.sha256(text.encode()).hexdigest()[:8]
    return OwnerRules(text=text, version=version or digest, origin=origin)


async def load_owner_rules() -> OwnerRules:
    async with get_session() as s:
        screen = await s.get(ConsoleStudioItemRow, ("inbox", "rules"))
        pref = await s.get(ConsolePrefRow, PREFS_KEY)
    for origin, value in (("screen", screen.body if screen else None),
                          ("prefs", pref.value if pref else None),
                          ("env", flags.text("INBOX_OWNER_RULES"))):
        if found := _text(value):
            return _rules(found[0], found[1], origin)
    return _rules(DEFAULT_RULES, None, "default")
