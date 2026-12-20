"""Раскладка тестов CI по шардам: каждый job гоняет свою часть, итог одинаков.

Делим по файлам, а не по тестам: фикстуры уровня модуля и порядок тестов
внутри файла остаются как при прогоне одним процессом. Раскладка жадная по
весу — самый тяжёлый файл в самый лёгкий шард. Тест на живом Postgres идёт
в среднем в восемь раз дольше юнит-теста (замер прогона 20.12.2026: 0,39 с
против 0,05 с), отсюда вес. Каждый шард собирает один и тот же набор и
считает одну и ту же раскладку, поэтому файл попадает ровно в один шард.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

PG_WEIGHT = 8


def parse_shard(spec: str) -> tuple[int, int]:
    """`"2/6"` → `(2, 6)`; номер шарда считается с единицы."""
    index, total = (int(part) for part in spec.split("/", 1))
    if not 1 <= index <= total:
        raise ValueError(f"PYTEST_SHARD={spec!r}: нужен вид k/n, 1 ≤ k ≤ n")
    return index, total


def file_weights(paths: Iterable[str]) -> Counter[str]:
    """Вес файла = число его тестов, тест на Postgres весит `PG_WEIGHT`."""
    weights: Counter[str] = Counter()
    for path in paths:
        weights[path] += PG_WEIGHT if "/integration/" in path.replace("\\", "/") else 1
    return weights


def assign(weights: Counter[str], total: int) -> dict[str, int]:
    """Файл → номер шарда (с единицы). Порядок детерминирован: вес, потом имя."""
    loads = [0] * total
    placed: dict[str, int] = {}
    for path in sorted(weights, key=lambda p: (-weights[p], p)):
        target = loads.index(min(loads))
        loads[target] += weights[path]
        placed[path] = target + 1
    return placed
