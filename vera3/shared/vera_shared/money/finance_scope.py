"""Личные каналы Финансов: точные пары (источник, аккаунт) из защищённой конфигурации.

Одно правило для Финансов пульта и для `/context/transaction` в brain-search:
события вне этих пар и вне проекта personal денежным контекстом не считаются.
"""
from __future__ import annotations

import json
import os

from vera_shared.projects.source_identity import is_veranda_mail

SOURCES = ("gmail", "telegram", "whatsapp", "instagram", "trello", "voice",
           "voice_command", "manual", "vera_memory")
PERSONAL_PROJECT = "personal"


def finance_scope() -> set[tuple[str, str]]:
    """Only exact personal channel/account pairs from the protected deployment."""
    try:
        entries = json.loads(os.environ.get("VERA_FINANCE_SOURCES") or "[]")
    except ValueError:
        return set()
    if not isinstance(entries, list):
        return set()
    return {(entry[0], entry[1]) for entry in entries
            if isinstance(entry, list) and len(entry) == 2 and all(isinstance(v, str) for v in entry)
            and entry[0] in SOURCES and entry[1].strip() and "*" not in entry[1]
            and not is_veranda_mail(entry[0], entry[1], None)}
