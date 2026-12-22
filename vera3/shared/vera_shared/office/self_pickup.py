"""Проекты, где исполнители берут свободные карточки сами (docs/office-self-pickup.md).

OFFICE_SELF_PICKUP: канонические ключи проектов через запятую. Переменной нет: `muai`. Пустая
строка возвращает прежнюю раздачу всем проектам. На проект действует ровно один путь: оферы,
адресные запросы и напоминания прежней раздачи таких карточек не касаются."""
from __future__ import annotations

import os
from typing import Any

from sqlalchemy import func

from vera_shared.office.routing.project_key import project_key_or_none

ENV = "OFFICE_SELF_PICKUP"
DEFAULT = "muai"


def self_pickup_projects() -> frozenset[str]:
    names = os.environ.get(ENV, DEFAULT).split(",")
    return frozenset(filter(None, (project_key_or_none(name) for name in names if name.strip())))


def is_self_pickup(project: str | None) -> bool:
    key = project_key_or_none(project)
    return key is not None and key in self_pickup_projects()


def in_self_pickup(project: Any) -> Any:
    """То же правило условием SQL для колонки проекта; NULL в проект не входит."""
    return func.coalesce(func.lower(func.trim(project)), "").in_(sorted(self_pickup_projects()))
