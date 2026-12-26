"""Переключатель DISPATCHER_MODE: off | live. По умолчанию off.

live использует ту же очередь заданий и транзакцию решения, что и Пульт.
Незнакомое значение = off (безопасная сторона), чтобы опечатка не включила службу.
"""
from __future__ import annotations

from typing import Literal

from vera_shared import flags

DispatcherMode = Literal["off", "live"]
ENV = "DISPATCHER_MODE"


def dispatcher_mode() -> DispatcherMode:
    return flags.mode(ENV)  # type: ignore[return-value]
