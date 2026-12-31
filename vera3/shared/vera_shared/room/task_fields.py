"""Проверка полей очереди задачи: project, depends_on."""
from __future__ import annotations

import re
from typing import Any

from vera_shared.room.task_links import validate_links
from vera_shared.room.task_refs import validate_refs
from vera_shared.room.task_status import HELD_STATUSES
from vera_shared.room.task_steps import validate_steps
from vera_shared.text_limits import MAX_TEXT_CHARS

ASSIGNED = "Исполнитель назначен, ожидается приём карточки"
MAX_DEPENDS_ON = 20
PROJECT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def validate_project(project: str) -> str:
    if not isinstance(project, str) or not PROJECT_RE.match(project):
        raise ValueError("project must match [A-Za-z0-9_.-]{1,64}")
    return project


#: Метка места, а не репозитория: исполнителей у неё нет, и карточка ждала бы вечно. Инфраструктура сервера
#: живёт в репозитории muai (infra, scripts), туда её карточки и идут.
_REPOSITORY = {"hetzner": "muai", "contabo": "muai", "server": "muai"}


def repository_project(project: str) -> str:
    """Проект новой карточки равен репозиторию, где её сделают."""
    return _REPOSITORY.get(project.casefold(), project)


def clean_responsible(value: str | None) -> str | None:
    """Метка ответственного: strip, ≤128; пустая = None (поле не меняется)."""
    text = (value or "").strip()
    if len(text) > 128:
        raise ValueError("responsible must be at most 128 chars")
    return text or None


def clean_decision_owner(value: str | None) -> str | None:
    """Free label of who must decide: strip, at most 64 chars, no control characters."""
    text = (value or "").strip()
    if len(text) > 64:
        raise ValueError("decision_owner must be at most 64 chars")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError("decision_owner must not contain control characters")
    return text or None


class InvalidDependsOn(ValueError):
    """depends_on breaks the contract. The text goes to the client and never repeats the input."""


def validate_depends_on(task_id: str, depends_on: list[str]) -> list[str]:
    if not isinstance(depends_on, list) or len(depends_on) > MAX_DEPENDS_ON:
        raise InvalidDependsOn(f"depends_on must be a list of at most {MAX_DEPENDS_ON} task_ids")
    for dep in depends_on:
        if not isinstance(dep, str) or not 1 <= len(dep) <= 128:
            raise InvalidDependsOn("depends_on items must be task_id strings of 1..128 chars")
    if task_id in depends_on:
        raise InvalidDependsOn("a task cannot depend on itself")
    if len(set(depends_on)) != len(depends_on):
        raise InvalidDependsOn("depends_on must not contain duplicates")
    return list(depends_on)


def check_changes(task_id: str, *, status: str | None = None, priority: int | None = None,
                  refs: list[dict[str, Any]] | None = None, project: str | None = None,
                  depends_on: list[str] | None = None, responsible: str | None = None,
                  steps: list[Any] | None = None, links: list[Any] | None = None, **_other: Any) -> dict[str, Any]:
    """Очищенные поля правки. Отказ виден без карточки, поэтому зовут и до обращения к базе."""
    if priority is not None and not 0 <= priority <= 3:
        raise ValueError("priority must be 0..3 (0 most urgent, default 2)")
    clean = {"refs": validate_refs(refs) if refs is not None else None,
             "depends_on": validate_depends_on(task_id, depends_on) if depends_on is not None else None,
             "project": validate_project(project) if project is not None else None,
             "responsible": clean_responsible(responsible),
             "steps": validate_steps(steps) if steps is not None else None,
             "links": validate_links(task_id, links) if links is not None else None}
    if status is not None and status not in HELD_STATUSES:
        raise ValueError(f"status while holding must be one of {', '.join(HELD_STATUSES)}")
    return clean


class IncompleteTask(ValueError):
    """Missing routing information in an incoming Office task."""


def validate_open_fields(task_id: str, *, project: str | None, priority: int | None,
                         auto_pickup: bool | None, depends_on: list[str] | None,
                         next_action: str | None, refs: list[dict[str, Any]] | None,
                         responsible: str | None = None, waiting_reason: str | None = None,
                         require_assignment: bool = True) -> dict[str, Any]:
    """Require actionable routing at intake. Internal workflows may manage their own holds."""
    if not task_id.strip():
        raise IncompleteTask("task_id must not be blank")
    responsible = clean_responsible(responsible)
    reason = (waiting_reason or "").strip()
    if require_assignment:
        missing = [name for name, value in (("project", project), ("responsible", responsible),
                                            ("next_action", next_action)) if not (value or "").strip()]
        if auto_pickup is None:
            auto_pickup = not reason
        if not auto_pickup and not reason:
            missing.append("waiting_reason")
        if missing:
            raise IncompleteTask("task_incomplete: provide " + ", ".join(missing))
        if reason and auto_pickup:
            raise IncompleteTask("waiting_reason requires auto_pickup=false")
        if len(reason) > MAX_TEXT_CHARS:
            raise IncompleteTask(f"waiting_reason must be at most {MAX_TEXT_CHARS} chars")
        auto_pickup = auto_pickup is True
    if priority is not None and not 0 <= priority <= 3:
        raise ValueError("priority must be 0..3 (0 most urgent, default 2)")
    if next_action is not None and len(next_action) > MAX_TEXT_CHARS:
        raise ValueError(f"next_action must be at most {MAX_TEXT_CHARS} chars")
    checked = {
        "project": repository_project(validate_project(project)) if project is not None else None,
        "priority": priority, "auto_pickup": auto_pickup, "next_action": next_action,
        "depends_on": (validate_depends_on(task_id, depends_on)
                       if depends_on is not None else None),
        "refs": validate_refs(refs) if refs is not None else None,
        "responsible": responsible, "waiting_reason": reason or None}
    return {k: v for k, v in checked.items() if v is not None}
