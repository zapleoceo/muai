"""О ком или о чём факт: `knowledge_facts.entity_id`. Одно правило на запись фактов и на страницы.

`entity:<entities.id>` — человек, организация или чат из графа, `project:<ключ>` — проект.
Тип человека или организации в ключ не входит: он может смениться, а факт должен остаться тем же.
"""
from __future__ import annotations

import re

_KEY = re.compile(r"(?:entity:[1-9][0-9]{0,17}|project:[a-z0-9][a-z0-9_-]{0,55})")


def entity_key(entity_id: int) -> str:
    return f"entity:{entity_id}"


def project_topic(project: str) -> str:
    return f"project:{project.strip().casefold()}"


def is_topic_key(key: str) -> bool:
    return _KEY.fullmatch(key) is not None


def entity_of(key: str) -> int | None:
    """Номер карточки графа; None — это проект или чужой ключ."""
    return int(key.removeprefix("entity:")) if key.startswith("entity:") and is_topic_key(key) else None
