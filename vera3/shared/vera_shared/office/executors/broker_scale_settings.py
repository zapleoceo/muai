"""Флаги расчёта числа серверных исполнителей (broker_scale.py): режим, потолок и оценки прогона.

Флаги читает `configured_settings` при создании цикла: неверное число роняет старт, а не такт."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from vera_shared import flags
from vera_shared.office.executors.broker_quota import QUOTA_REQUIRED

Mode = Literal["off", "shadow", "on"]
MODE_ENV = "OFFICE_BROKER_AUTOSCALE"
MAX_ENV = "OFFICE_BROKER_SCALE_MAX"
RUN_QUOTA_ENV = "OFFICE_BROKER_RUN_QUOTA"
RUN_PEAK_ENV = "OFFICE_BROKER_RUN_PEAK_MB"
RESERVE_ENV = "OFFICE_BROKER_HOST_RESERVE_MB"

#: общий потолок по умолчанию — прежний программный потолок `/n` (MAX_PARALLEL_CAP)
DEFAULT_MAX = 4
#: выше не поднимается даже флагом; office_executors.max_parallel допускает до 16
HARD_MAX = 10

#: оценка расхода одного прогона, процентов окна (резерв, пока пилот не измерил своё)
DEFAULT_RUN_QUOTA = {"5h": 10.0, "week": 2.0}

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


def parse_run_quota(raw: str | None) -> dict[str, float]:
    """`5h:10,week:2` — оценка расхода одного прогона в процентах окна."""
    quota = dict(DEFAULT_RUN_QUOTA)
    for entry in (raw or "").split(","):
        if not entry.strip():
            continue
        window, _, value = entry.strip().partition(":")
        if window not in QUOTA_REQUIRED:
            raise ValueError(f"{RUN_QUOTA_ENV} entries look like 5h:10,week:2, got {entry!r}")
        cost = _positive(value, RUN_QUOTA_ENV, 0.0)  # пустое — 0.0, и ниже отказ
        if cost <= 0 or cost > 100:
            raise ValueError(f"{RUN_QUOTA_ENV}: {window} is above 0 and at most 100")
        quota[window] = cost
    return quota


@dataclass(frozen=True)
class ScaleSettings:
    mode: Mode = "off"
    max_total: int = DEFAULT_MAX
    run_quota: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_RUN_QUOTA))
    run_peak_mb: float = DEFAULT_RUN_PEAK_MB
    reserve_mb: float = DEFAULT_RESERVE_MB


def configured_settings() -> ScaleSettings:
    """Флаги читаются при создании цикла: неверное число роняет старт, а не такт."""
    return ScaleSettings(flags.mode(MODE_ENV),  # type: ignore[arg-type]
                         parse_max(flags.text(MAX_ENV)),
                         parse_run_quota(flags.text(RUN_QUOTA_ENV)),
                         _positive(flags.text(RUN_PEAK_ENV), RUN_PEAK_ENV, DEFAULT_RUN_PEAK_MB),
                         _positive(flags.text(RESERVE_ENV), RESERVE_ENV, DEFAULT_RESERVE_MB))
