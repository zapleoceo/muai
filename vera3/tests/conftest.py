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

# Тесты идут по боевому пути разбора: единый разбор, как в проде (docs/server-dispatcher.md).
# Тесты пути отката помечены `inbox_legacy`, им фикстура ниже ставит INBOX_TRIAGE=legacy.
os.environ.setdefault("INBOX_TRIAGE", "one")
# В SQLite нет триггера миграции 091, поэтому решение по умолчанию читается из KV. Тесты на
# Postgres с миграциями 090 и 091 снимают INBOX_STORE и читают inbox_items, как прод.
os.environ.setdefault("INBOX_STORE", "kv")
LEGACY = "inbox_legacy"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", f"{LEGACY}: тест пути отката, идёт с INBOX_TRIAGE=legacy")
    use_worker_database(os.environ)


@pytest.fixture(autouse=True)
def _inbox_triage_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Путь отката только по явной пометке. Тест может сам переключить режим поверх неё."""
    if request.node.get_closest_marker(LEGACY):
        monkeypatch.setenv("INBOX_TRIAGE", "legacy")


@pytest.fixture
def owner_awake(monkeypatch):
    """Рабочее окно владельца круглые сутки: итог теста не зависит от часа его запуска."""
    from vera_shared.owner_mail import policy
    monkeypatch.setattr(policy, "MORNING", 0)
    monkeypatch.setattr(policy, "EVENING", 24)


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
