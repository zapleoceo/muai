from __future__ import annotations

import re
import runpy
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


def test_every_browser_test_runs_in_ci_whatever_its_name(monkeypatch):
    unit = Path(__file__).parent
    root = unit.parents[2]
    scripts = root / "vera3/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    plan = runpy.run_path(str(scripts / "ci_test_plan.py"))["plan"]
    texts = {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
             for path in unit.glob("test_*.py")}
    result = plan(["vera3/services/dashboard/src/dashboard/console/static/console.js"], texts, {}, full=True)
    chosen = {Path(path).name for path in result["browser_tests"]}
    opens_a_page = re.compile(r"await (?:\w+\.)?(?:open_console|new_page|new_context)\(")
    assert {Path(path).name for path, text in texts.items()
            if path.endswith("_browser.py") or opens_a_page.search(text)} <= chosen
    assert "test_board_filter_recovery.py" in chosen
    assert "test_ci_test_plan.py" not in chosen


def test_the_groups_start_after_their_tests_are_collected_on_the_same_packages():
    jobs = yaml.safe_load(
        (Path(__file__).parents[3] / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))["jobs"]
    collect = jobs["collect"]
    assert collect["strategy"]["matrix"]["packages"] == "${{ fromJSON(needs.docs.outputs.plan).collect }}"
    collect_step = next(step for step in collect["steps"] if step.get("name") == "Collect")
    assert any("ci_install.sh ${{ matrix.packages }}" in step.get("run", "") for step in collect["steps"])
    assert "tests=(tests/)" in collect_step["run"]
    assert 'pytest "${tests[@]}" --collect-only' in collect_step["run"]
    for group, packages in (("test-shard", "test"), ("console-e2e", "e2e")):
        runs = [step.get("run", "") for step in jobs[group]["steps"]]
        assert "collect" in jobs[group]["needs"]
        assert any(f"ci_install.sh {packages}" in run for run in runs)
    browser_step = next(step for step in jobs["console-e2e"]["steps"] if step.get("name", "").startswith("Console in"))
    assert collect_step["env"]["TEST_FILES"] == browser_step["env"]["TEST_FILES"]
    assert 'pytest -q "${tests[@]}"' in browser_step["run"]
    given = [collect_step["env"], jobs["test-shard"]["env"]]
    assert all({"TOKEN_SECRET", "INTERNAL_SECRET"} <= env.keys() for env in given)
    assert all(env["RUN_INTEGRATION_TESTS"] == "1" for env in given)
    assert collect_step["env"]["TEST_DATABASE_URL"] == jobs["test-shard"]["env"]["TEST_DATABASE_URL"]
    assert not any("DATABASE_URL" in env for env in given)
