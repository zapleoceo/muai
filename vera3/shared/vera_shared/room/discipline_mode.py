"""Переключатель OFFICE_DISCIPLINE: off | shadow | on. По умолчанию shadow — только журнал
office_discipline_log; on — ещё и действия, а напоминания сторожа о контрольной точке
уступают место лестнице O1 (иначе карточка получила бы два напоминания)."""
from __future__ import annotations

import os
from typing import Literal

DisciplineMode = Literal["off", "shadow", "on"]
ENV = "OFFICE_DISCIPLINE"
_KNOWN = ("off", "shadow", "on")


def discipline_mode() -> DisciplineMode:
    value = (os.environ.get(ENV) or "shadow").strip().lower() or "shadow"
    if value not in _KNOWN:
        raise ValueError(f"{ENV} must be one of {', '.join(_KNOWN)}, got {value!r}")
    return value  # type: ignore[return-value]
