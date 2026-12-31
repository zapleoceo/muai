"""Связи карточки без ожидания: «связана» и «дубль». «Блокирует» живёт в `depends_on`."""
from __future__ import annotations

from typing import Any

RELATED, DUPLICATE = KINDS = ("related", "duplicate")
LINKS_FORMAT = "[{task_id: id карточки, kind: related|duplicate}]"


def validate_links(task_id: str, links: list[Any]) -> list[dict[str, str]]:
    """Список заменяется целиком. На одну карточку одна связь, последняя."""
    if not isinstance(links, list):
        raise ValueError(f"links must be a list: {LINKS_FORMAT}")
    clean: dict[str, str] = {}
    for index, item in enumerate(links):
        if not isinstance(item, dict) or set(item) != {"task_id", "kind"}:
            raise ValueError(f"links[{index}]: allowed {LINKS_FORMAT}")
        other, kind = item["task_id"], item["kind"]
        if not isinstance(other, str) or not 1 <= len(other.strip()) <= 128:
            raise ValueError(f"links[{index}].task_id must be a string of 1..128 chars")
        if kind not in KINDS:
            raise ValueError(f"links[{index}].kind must be one of {', '.join(KINDS)}")
        if other.strip() == task_id:
            raise ValueError("a task cannot be linked to itself")
        clean[other.strip()] = kind
    return [{"task_id": other, "kind": kind} for other, kind in clean.items()]
