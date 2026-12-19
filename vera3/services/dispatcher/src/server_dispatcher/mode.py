"""Переключатель DISPATCHER_MODE: off | shadow. По умолчанию off — служба ничего не делает.

shadow — решает каждое новое входящее и пишет решение, шаги и замер SLA только в свою
таблицу. Боевого режима здесь нет: он появится отдельным выкатом после суток замера SLA.
Незнакомое значение = off (безопасная сторона), чтобы опечатка не включила службу.
"""
from __future__ import annotations

import os
from typing import Literal

DispatcherMode = Literal["off", "shadow"]
ENV = "DISPATCHER_MODE"
_KNOWN: tuple[DispatcherMode, ...] = ("off", "shadow")


def dispatcher_mode() -> DispatcherMode:
    value = (os.environ.get(ENV) or "off").strip().lower()
    for known in _KNOWN:
        if value == known:
            return known
    return "off"
