"""Правила владельца для диспетчера (T1, решение после v4): текст, который владелец правит сам.

Порядок: `console_prefs['dispatcher.rules']` (T1) → поле экрана I2 (`console_studio_items`
kind=inbox, id=rules) → `INBOX_OWNER_RULES` → правило по умолчанию. Читаются заново на каждое
решение: правка владельца действует без выката.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsolePrefRow, ConsoleStudioItemRow

PREFS_KEY = "dispatcher.rules"
DEFAULT_RULES = (
    "Рабочие сообщения по SinOS и IT STEP: разбирать и показывать во Входящих, "
    "задачи в Офисе не создавать."
)
MAX_CHARS = 4000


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
        pref = await s.get(ConsolePrefRow, PREFS_KEY)
        screen = await s.get(ConsoleStudioItemRow, ("inbox", "rules"))
    for origin, value in (("prefs", pref.value if pref else None),
                          ("screen", screen.body if screen else None),
                          ("env", os.environ.get("INBOX_OWNER_RULES"))):
        if found := _text(value):
            return _rules(found[0], found[1], origin)
    return _rules(DEFAULT_RULES, None, "default")
