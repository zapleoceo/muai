"""Шарды CI: `PYTEST_SHARD=k/n` оставляет в прогоне только свою часть файлов.

Без переменной ничего не меняет — локальный `pytest tests/` идёт целиком.
Логика раскладки — в `ci_shard.py`.
"""
from __future__ import annotations

import os

import pytest
from ci_shard import assign, file_weights, parse_shard


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    spec = os.environ.get("PYTEST_SHARD")
    if not spec:
        return
    index, total = parse_shard(spec)
    placed = assign(file_weights(item.nodeid.split("::", 1)[0] for item in items), total)
    keep = [item for item in items if placed[item.nodeid.split("::", 1)[0]] == index]
    dropped = [item for item in items if placed[item.nodeid.split("::", 1)[0]] != index]
    config.hook.pytest_deselected(items=dropped)
    items[:] = keep
