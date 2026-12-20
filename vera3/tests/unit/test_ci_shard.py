from __future__ import annotations

import pytest
from ci_shard import PG_WEIGHT, assign, file_weights, parse_shard


def test_parse_shard_counts_from_one():
    assert parse_shard("2/6") == (2, 6)


@pytest.mark.parametrize("spec", ["0/4", "5/4", "x/4"])
def test_parse_shard_rejects_bad_spec(spec):
    with pytest.raises(ValueError):
        parse_shard(spec)


def test_postgres_tests_weigh_more():
    weights = file_weights(["tests/unit/test_a.py", "tests/unit/test_a.py", "tests/integration/test_b_pg.py"])
    assert weights == {"tests/unit/test_a.py": 2, "tests/integration/test_b_pg.py": PG_WEIGHT}


def test_every_file_lands_in_exactly_one_shard_and_load_is_even():
    weights = file_weights(f"tests/unit/test_{i % 40}.py" for i in range(4000))
    placed = assign(weights, 4)
    assert set(placed) == set(weights)
    loads = [sum(w for p, w in weights.items() if placed[p] == k) for k in (1, 2, 3, 4)]
    assert max(loads) - min(loads) <= max(weights.values())


def test_assignment_does_not_depend_on_collection_order():
    paths = [f"tests/unit/test_{i}.py" for i in range(30)] * 3
    assert assign(file_weights(paths), 5) == assign(file_weights(reversed(paths)), 5)
