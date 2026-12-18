"""Connected projects (SIM, Sniffer, Veranda) are read-only from the console and from Studio.

Their own services own those tasks and guard rules; an owner click here must not race them.
Matching is exact: a project is protected only if its whole name is on the allowlist, so a
look-alike such as ``Simulator`` or ``Veranda-docs`` stays editable.
"""
from __future__ import annotations

PROTECTED_PROJECTS = frozenset({
    "sim", "sniff", "sniffer", "snifferbot", "sniffer-bot", "sniffer_bot", "veranda",
    "сим", "сниф", "снифер", "сниффер", "веранда",
})
# Tasks of the Veranda bot carry no project of their own; their ids are ``vb-<n>``.
PROTECTED_TASK_PREFIX = "vb-"
TASK_REFUSED = "Подключённый проект доступен только для просмотра"
GUARD_REFUSED = "Правила подключённых проектов доступны только для просмотра"


def is_protected_task(project: str | None, task_id: str) -> bool:
    return ((project or "").strip().casefold() in PROTECTED_PROJECTS
            or task_id.startswith(PROTECTED_TASK_PREFIX))


def is_protected_guard(key: str) -> bool:
    """Guard keys are ``<project>_<rule>``: protected when the project segment is."""
    return key.casefold().split("_", 1)[0] in PROTECTED_PROJECTS
