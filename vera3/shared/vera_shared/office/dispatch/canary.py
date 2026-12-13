"""Канарейка боевых оферов: OFFICE_DISPATCH_CANARY — канонические ключи проектов через
запятую. Читается при каждом проходе и при каждом accept: очистка флага сразу запрещает
новые accept, не дожидаясь срока открытых оферов (room #8903). Пусто — оферов нет."""
from __future__ import annotations

import os

from vera_shared.office.routing.project_key import project_key_or_none

ENV = "OFFICE_DISPATCH_CANARY"


def canary_projects() -> frozenset[str]:
    names = os.environ.get(ENV, "").split(",")
    return frozenset(filter(None, (project_key_or_none(n) for n in names if n.strip())))


def is_canary(project: str | None) -> bool:
    key = project_key_or_none(project)
    return key is not None and key in canary_projects()
