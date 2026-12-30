"""Переключатели Финансиста: on | off, по умолчанию on.

FINANCIER=off — весь агент: ничего не читает, не пишет и не зовёт модель.
FINANCIER_BACKLOG=off — очередь старых операций стоит, новые разбираются.
"""
from __future__ import annotations

from vera_shared import flags

ENV = "FINANCIER"
BACKLOG_ENV = "FINANCIER_BACKLOG"


def enabled() -> bool:
    return flags.on(ENV)


def backlog_enabled() -> bool:
    return enabled() and flags.on(BACKLOG_ENV)
