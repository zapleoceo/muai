"""Раскладка тестов CI по шардам: каждый job гоняет свою часть, итог одинаков.

Делим по файлам, а не по тестам: фикстуры уровня модуля и порядок тестов
внутри файла остаются как при прогоне одним процессом. Раскладка жадная по
времени — самый долгий файл в самый лёгкий шард. Время файла берётся из
`ci_shard_timings.json` (замер прогона одним процессом 20.12.2026); для
нового файла — оценка по числу тестов: юнит-тест 0,05 с, тест на живом
Postgres 0,4 с (средние того же замера). По одному числу тестов раскладка
давала шарды от 1,8 до 4,7 мин. Каждый шард собирает один и тот же набор и
считает одну и ту же раскладку, поэтому файл попадает ровно в один шард.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path

TIMINGS_PATH = Path(__file__).with_name("ci_shard_timings.json")
UNIT_TEST_S = 0.05
PG_TEST_S = 0.4


def parse_shard(spec: str) -> tuple[int, int]:
    """`"2/6"` → `(2, 6)`; номер шарда считается с единицы."""
    index, total = (int(part) for part in spec.split("/", 1))
    if not 1 <= index <= total:
        raise ValueError(f"PYTEST_SHARD={spec!r}: нужен вид k/n, 1 ≤ k ≤ n")
    return index, total


def load_timings(path: Path = TIMINGS_PATH) -> dict[str, float]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def file_weights(paths: Iterable[str], timings: Mapping[str, float]) -> dict[str, float]:
    """Вес файла в секундах: замер, если он есть, иначе оценка по числу тестов."""
    counts: Counter[str] = Counter(path.replace("\\", "/") for path in paths)
    return {
        path: timings.get(path) or n * (PG_TEST_S if "/integration/" in path else UNIT_TEST_S)
        for path, n in counts.items()
    }


def assign(weights: Mapping[str, float], total: int) -> dict[str, int]:
    """Файл → номер шарда (с единицы). Порядок детерминирован: вес, потом имя."""
    loads = [0.0] * total
    placed: dict[str, int] = {}
    for path in sorted(weights, key=lambda p: (-weights[p], p)):
        target = loads.index(min(loads))
        loads[target] += weights[path]
        placed[path] = target + 1
    return placed
