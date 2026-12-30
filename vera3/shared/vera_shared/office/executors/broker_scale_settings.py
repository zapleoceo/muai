"""Флаги расчёта числа серверных исполнителей (broker_scale.py): режим, потолок и оценки прогона.

Флаги читает `configured_settings` при создании цикла: неверное число роняет старт, а не такт."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from vera_shared import flags

Mode = Literal["off", "shadow", "on"]
MODE_ENV = "OFFICE_BROKER_AUTOSCALE"
MAX_ENV = "OFFICE_BROKER_SCALE_MAX"
RUN_PEAK_ENV = "OFFICE_BROKER_RUN_PEAK_MB"
RESERVE_ENV = "OFFICE_BROKER_HOST_RESERVE_MB"

#: общий потолок по умолчанию — прежний программный потолок `/n` (MAX_PARALLEL_CAP)
DEFAULT_MAX = 16
#: выше не поднимается даже флагом; office_executors.max_parallel допускает до 16
HARD_MAX = 16

#: оценка пика памяти одного прогона (CLI агента и его инструменты), МБ. Замер 25.12 на проде:
#: 11 прогонов Claude, пик 178 МБ (anon+shmem+swap); у Codex только старт CLI, до 485 МБ
DEFAULT_RUN_PEAK_MB = 512
#: запас памяти для системы, Веры и брокера, МБ
DEFAULT_RESERVE_MB = 1024


def _positive(raw: str | None, env: str, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{env} is a positive number, got {raw!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{env} is a positive number, got {raw!r}")
    return value


def parse_max(raw: str | None) -> int:
    value = _positive(raw, MAX_ENV, DEFAULT_MAX)
    if value != int(value) or value > HARD_MAX:
        raise ValueError(f"{MAX_ENV} is a whole number from 1 to {HARD_MAX}, got {raw!r}")
    return int(value)


@dataclass(frozen=True)
class ScaleSettings:
    mode: Mode = "off"
    max_total: int = DEFAULT_MAX
    run_peak_mb: float = DEFAULT_RUN_PEAK_MB
    reserve_mb: float = DEFAULT_RESERVE_MB


def configured_settings() -> ScaleSettings:
    """Флаги читаются при создании цикла: неверное число роняет старт, а не такт."""
    return ScaleSettings(flags.mode(MODE_ENV),  # type: ignore[arg-type]
                         parse_max(flags.text(MAX_ENV)),
                         _positive(flags.text(RUN_PEAK_ENV), RUN_PEAK_ENV, DEFAULT_RUN_PEAK_MB),
                         _positive(flags.text(RESERVE_ENV), RESERVE_ENV, DEFAULT_RESERVE_MB))
