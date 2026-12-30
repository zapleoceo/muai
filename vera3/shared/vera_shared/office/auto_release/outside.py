"""Выкладка сообщила, что остановилась не из-за правки. Без настроек: модуль читает и приём почты."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

#: начало названия шага, которым выкладка сообщает: остановилась не из-за правки. Дальше идёт причина
OUTSIDE = "Правка ни при чём"


def outside_reason(jobs: Iterable[dict[str, Any]]) -> str | None:
    """Причина остановки выкладки, в которой правка не виновата. None: выкладка её не назвала."""
    names = (str(step.get("name")) for job in jobs for step in job.get("steps") or ()
             if step.get("conclusion") == "success")
    return next((name.removeprefix(OUTSIDE).lstrip(": ") for name in names if name.startswith(OUTSIDE)), None)
