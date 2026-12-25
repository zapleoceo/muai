"""Переключатель DISPATCHER_MODE: off | shadow | live. По умолчанию off.

shadow — решает каждое новое входящее и пишет решение, шаги и замер SLA только в свою
таблицу. Live использует ту же очередь заданий и транзакцию решения, что и Пульт.
Незнакомое значение = off (безопасная сторона), чтобы опечатка не включила службу.
"""
from __future__ import annotations

from typing import Literal

from vera_shared import flags

DispatcherMode = Literal["off", "shadow", "live"]
ENV = "DISPATCHER_MODE"


def dispatcher_mode() -> DispatcherMode:
    return flags.mode(ENV)  # type: ignore[return-value]
