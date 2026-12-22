"""Переключатели Финансиста: off | on, по умолчанию off.

FINANCIER — весь агент: ничего не читает, не пишет и не зовёт модель.
FINANCIER_BACKLOG — очередь старых операций, работает только вместе с FINANCIER.
Незнакомое значение = off (безопасная сторона): опечатка ничего не включит.
"""
from __future__ import annotations

import os

ENV = "FINANCIER"
BACKLOG_ENV = "FINANCIER_BACKLOG"


def _on(name: str) -> bool:
    return (os.environ.get(name) or "off").strip().lower() == "on"


def enabled() -> bool:
    return _on(ENV)


def backlog_enabled() -> bool:
    return enabled() and _on(BACKLOG_ENV)
