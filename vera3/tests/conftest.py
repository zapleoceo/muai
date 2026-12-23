"""Шарды CI: `PYTEST_SHARD=k/n` оставляет в прогоне только свою часть файлов.

Без переменной ничего не меняет — локальный `pytest tests/` идёт целиком.
Логика раскладки — в `ci_shard.py`. Внутри шарда процессы pytest-xdist берут
каждый свою базу (`ci_worker_db.py`).
"""
from __future__ import annotations

import os

import pytest
from ci_shard import assign, file_weights, load_timings, parse_shard
from ci_worker_db import use_worker_database

# Прежние тесты разбора проверяют путь отката (docs/server-dispatcher.md). Тесты единого разбора
# включают INBOX_TRIAGE=one сами: test_inbox_one_triage.py и test_inbox_one_triage_pg.py.
os.environ.setdefault("INBOX_TRIAGE", "legacy")


def pytest_configure(config: pytest.Config) -> None:
    use_worker_database(os.environ)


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
