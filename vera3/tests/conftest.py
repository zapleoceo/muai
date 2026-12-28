"""Шарды CI: `PYTEST_SHARD=k/n` оставляет в прогоне только свою часть файлов.

Без переменной ничего не меняет — локальный `pytest tests/` идёт целиком.
Логика раскладки — в `ci_shard.py`. Внутри шарда процессы pytest-xdist берут
каждый свою базу (`ci_worker_db.py`).
"""
from __future__ import annotations

import json
import os
from datetime import UTC
from pathlib import Path

import ci_timing_report
import pytest
from ci_shard import assign, file_weights, load_timings, parse_shard
from ci_worker_db import use_worker_database

# В SQLite нет триггера миграции 091, поэтому решение по умолчанию читается из KV. Тесты на
# Postgres с миграциями 090 и 091 снимают INBOX_STORE и читают inbox_items, как прод.
os.environ.setdefault("INBOX_STORE", "kv")


def pytest_configure(config: pytest.Config) -> None:
    use_worker_database(os.environ)
    ci_timing_report.pytest_configure(config)


@pytest.fixture(params=[2, 23])
def owner_night(request, monkeypatch):
    """02:00 и 23:00 у владельца для всех, кто пишет ему лично."""
    from vera_shared.timeutil import owner_local, utc_naive_now
    now = owner_local(utc_naive_now()).replace(hour=request.param, minute=0).astimezone(UTC).replace(tzinfo=None)
    for module in ("vera_shared.db.duet_pending", "vera_shared.db.duet_own", "bot_telegram.duet_approval",
                   "bot_telegram.own_messages", "bot_telegram.office_questions", "bot_telegram.react_notify"):
        monkeypatch.setattr(f"{module}.utc_naive_now", lambda: now)
    return now


def _file_of(item: pytest.Item) -> str:
    return item.nodeid.split("::", 1)[0].replace("\\", "/")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    spec = os.environ.get("PYTEST_SHARD")
    if not spec:
        return
    index, total = parse_shard(spec)
    timings = load_timings()
    # Every shard receives the same snapshot from one upstream job. Only costs change.
    if plan := os.environ.get("CI_TIMING_PLAN"):
        profile = "browser" if os.environ.get("CONSOLE_E2E") == "1" else "server"
        timings.update(json.loads(Path(plan).read_text(encoding="utf-8")).get(profile, {}))
    placed = assign(file_weights((_file_of(i) for i in items), timings), total)
    keep = [item for item in items if placed[_file_of(item)] == index]
    config.hook.pytest_deselected(items=[item for item in items if placed[_file_of(item)] != index])
    items[:] = keep
