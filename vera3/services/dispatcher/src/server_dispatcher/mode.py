"""Переключатель DISPATCHER_MODE: off | shadow | live. По умолчанию off.

shadow — решает каждое новое входящее и пишет решение, шаги и замер SLA только в свою
таблицу. Live использует ту же очередь заданий и транзакцию решения, что и Пульт.
Незнакомое значение = off (безопасная сторона), чтобы опечатка не включила службу.
"""
from __future__ import annotations

import os
from typing import Literal

DispatcherMode = Literal["off", "shadow", "live"]
ENV = "DISPATCHER_MODE"
_KNOWN: tuple[DispatcherMode, ...] = ("off", "shadow", "live")


def dispatcher_mode() -> DispatcherMode:
    value = (os.environ.get(ENV) or "off").strip().lower()
    for known in _KNOWN:
        if value == known:
            return known
    return "off"
