from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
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


def test_every_browser_test_runs_in_ci_whatever_its_name():
    unit = Path(__file__).parent
    workflow = (unit.parents[2] / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
    word = re.search(r"pytest \$\(grep -lw (\w+) tests/unit/test_\*\.py\)", workflow)[1]
    texts = {path.name: path.read_text(encoding="utf-8") for path in unit.glob("test_*.py")}
    chosen = {name for name, text in texts.items() if re.search(rf"\b{word}\b", text)}
    opens_a_page = re.compile(r"await (?:\w+\.)?(?:open_console|new_page|new_context)\(")
    assert {name for name, text in texts.items() if name.endswith("_browser.py") or opens_a_page.search(text)} <= chosen
    assert "test_board_filter_recovery.py" in chosen


def test_collection_runs_in_parallel_and_remains_required_for_full_ci():
    jobs = yaml.safe_load(
        (Path(__file__).parents[3] / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))["jobs"]
    collect_runs = [step.get("run", "") for step in jobs["collect"]["steps"]]
    sets = {"test": "tests/", "e2e": "$(grep -lw chromium tests/unit/test_*.py)"}
    assert "e2e-packages" in jobs["collect"]["strategy"]["matrix"]["packages"]
    assert "collect" in jobs["test"]["needs"]
    assert "needs.docs.outputs.full == 'true' && needs.collect.result == 'success'" in jobs["test"]["if"]
    for group, packages in (("test-shard", "test"), ("console-e2e", "e2e")):
        runs = [step.get("run", "") for step in jobs[group]["steps"]]
        assert jobs[group]["needs"] == ["docs", "quality"]
        assert any(f"ci_install.sh {packages}" in run for run in runs)
        assert any(f"pytest {sets[packages]} " in run for run in runs)
        assert any(f"pytest {sets[packages]} --collect-only" in run for run in collect_runs)
    given = [*(step.get("env", {}) for step in jobs["collect"]["steps"]), jobs["test-shard"]["env"]]
    assert sum({"TOKEN_SECRET", "INTERNAL_SECRET"} <= env.keys() for env in given) == 2
    assert not any("DATABASE_URL" in env for env in given)
