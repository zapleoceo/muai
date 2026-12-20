from __future__ import annotations

import pytest
from ci_shard import (
    PG_TEST_S,
    UNIT_TEST_S,
    assign,
    file_weights,
    load_timings,
    parse_shard,
)


def test_parse_shard_counts_from_one():
    assert parse_shard("2/6") == (2, 6)


@pytest.mark.parametrize("spec", ["0/4", "5/4", "x/4"])
def test_parse_shard_rejects_bad_spec(spec):
    with pytest.raises(ValueError):
        parse_shard(spec)


def test_measured_time_wins_and_new_files_are_estimated():
    paths = ["tests/unit/a.py", "tests/unit/a.py", "tests/unit/b.py", "tests/integration/c_pg.py"]
    weights = file_weights(paths, {"tests/unit/b.py": 9.0})
    assert weights == {"tests/unit/a.py": 2 * UNIT_TEST_S, "tests/unit/b.py": 9.0,
                       "tests/integration/c_pg.py": PG_TEST_S}


def test_every_file_lands_in_exactly_one_shard_and_load_is_even():
    weights = {f"tests/unit/test_{i}.py": float(i % 7 + 1) for i in range(60)}
    placed = assign(weights, 4)
    assert set(placed) == set(weights)
    loads = [sum(w for p, w in weights.items() if placed[p] == k) for k in (1, 2, 3, 4)]
    assert max(loads) - min(loads) <= max(weights.values())


def test_assignment_does_not_depend_on_collection_order():
    paths = [f"tests/unit/test_{i}.py" for i in range(30)] * 3
    assert assign(file_weights(paths, {}), 5) == assign(file_weights(reversed(paths), {}), 5)


def test_committed_timings_are_readable():
    timings = load_timings()
    assert timings and all(path.startswith("tests/") and seconds >= 0 for path, seconds in timings.items())
