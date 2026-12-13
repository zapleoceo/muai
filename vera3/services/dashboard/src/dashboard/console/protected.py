"""Connected projects (SIM, Sniffer, Veranda) are read-only from the console and from Studio.

Their own services own those tasks and guard rules; an owner click here must not race them.
"""
from __future__ import annotations

PROTECTED = ("sim", "sniff", "veranda", "сим", "сниф", "веранд")
TASK_REFUSED = "Подключённый проект доступен только для просмотра"
GUARD_REFUSED = "Правила подключённых проектов доступны только для просмотра"


def is_protected_task(project: str | None, task_id: str) -> bool:
    return (project or "").strip().casefold().startswith(PROTECTED) or task_id.startswith("vb-")


def is_protected_guard(key: str) -> bool:
    return key.casefold().startswith(PROTECTED)
