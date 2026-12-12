"""Канонический ключ проекта для допусков и маршрутизации: trim + casefold, затем только
непустой ASCII `KEY_RE` (room #8799). «Vera», «vera » и «VERA» — один проект; допуски
пишутся и ищутся только по ключу, CHECK миграции 074 держит тот же алфавит."""
from __future__ import annotations

import re

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


class BadProjectKey(ValueError):
    """Имя проекта не сводится к допустимому ключу (пусто, не ASCII, длинное)."""


def project_key(name: str) -> str:
    stripped = name.strip()
    # ASCII проверяется до casefold: он сводит часть не-ASCII (K, ſ) к ASCII-ключу (#8803)
    key = stripped.casefold() if stripped.isascii() else ""
    if not KEY_RE.fullmatch(key):
        raise BadProjectKey(f"bad project {name!r}")
    return key


def project_key_or_none(name: str | None) -> str | None:
    """Для горячего пути: недопустимое или пустое имя — None («неизвестный проект»)."""
    try:
        return project_key(name) if name is not None else None
    except BadProjectKey:
        return None
