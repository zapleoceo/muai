"""Переключатель FINANCIER: off | on. По умолчанию off — служба ничего не читает, не пишет и не зовёт модель.

Незнакомое значение = off (безопасная сторона): опечатка не включит агента.
"""
from __future__ import annotations

import os

ENV = "FINANCIER"


def enabled() -> bool:
    return (os.environ.get(ENV) or "off").strip().lower() == "on"
