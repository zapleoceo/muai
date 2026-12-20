"""Шарды CI: `PYTEST_SHARD=k/n` оставляет в прогоне только свою часть файлов.

Без переменной ничего не меняет — локальный `pytest tests/` идёт целиком.
Логика раскладки — в `ci_shard.py`.
"""
from __future__ import annotations

import os

import pytest
from ci_shard import assign, file_weights, load_timings, parse_shard


def _file_of(item: pytest.Item) -> str:
    return item.nodeid.split("::", 1)[0].replace("\\", "/")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    spec = os.environ.get("PYTEST_SHARD")
    if not spec:
        return
    index, total = parse_shard(spec)
    placed = assign(file_weights((_file_of(i) for i in items), load_timings()), total)
    keep = [item for item in items if placed[_file_of(item)] == index]
    config.hook.pytest_deselected(items=[item for item in items if placed[_file_of(item)] != index])
    items[:] = keep
