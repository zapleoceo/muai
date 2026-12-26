"""Ordinary PRs test related files; release CI alone runs the full suite."""
from __future__ import annotations

import runpy
from collections.abc import Callable
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
UNIT = "vera3/tests/unit/"
SOURCE = "vera3/services/dashboard/src/dashboard/"


@pytest.fixture
def make_plan(monkeypatch: pytest.MonkeyPatch) -> Callable:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return runpy.run_path(str(SCRIPTS / "ci_test_plan.py"))["plan"]


def test_backend_pull_request_runs_related_unit_tests_without_chromium(make_plan: Callable) -> None:
    tests = {
        f"{UNIT}test_absent_responsible.py": "from dashboard import absent_responsible\n",
        f"{UNIT}test_state_browser.py": "from dashboard import absent_responsible\n",
        f"{UNIT}test_unrelated.py": "import json\n",
    }
    result = make_plan([f"{SOURCE}absent_responsible.py"], tests, {}, full=False)
    assert not result["browser"]
    assert result["unit_tests"] == ["tests/unit/test_absent_responsible.py"]


def test_interface_pr_and_release_use_different_browser_scopes(make_plan: Callable) -> None:
    source = f"{SOURCE}console/static/js/views/kanban.js"
    tests = {
        f"{UNIT}test_kanban.py": 'async def test_view(chromium):\n    "kanban.js"\n',
        f"{UNIT}test_other_browser.py": "async def test_other(chromium): pass\n",
    }
    short = make_plan([source], tests, {}, full=False)
    full = make_plan([source], tests, {}, full=True)
    assert short["browser"] and short["browser_tests"] == ["tests/unit/test_kanban.py"]
    assert short["browser_shards"] == [1]
    assert full["browser"] and full["browser_shards"] == [1, 2, 3, 4, 5]
    assert full["browser_tests"] == ["tests/unit/test_kanban.py", "tests/unit/test_other_browser.py"]
    assert full["collect"] == ["test", "e2e-packages"]
    assert make_plan([f"{SOURCE}absent_responsible.py"], tests, {}, full=True)["collect"] == ["test"]


def test_edited_browser_file_and_unmatched_ui_have_a_chromium_plan(make_plan: Callable) -> None:
    browser = f"{UNIT}test_console_browser.py"
    tests = {browser: "async def test_console(chromium): pass\n"}
    for path in (browser, f"{SOURCE}console/static/css/added.css"):
        result = make_plan([path], tests, {}, full=False)
        assert result["browser_tests"] == ["tests/unit/test_console_browser.py"]
    assert not make_plan(["vera3/services/zalo/server.mjs"], tests, {}, full=False)["browser"]


def test_plan_unit_test_that_mentions_browser_fixtures_does_not_launch_browser(make_plan: Callable) -> None:
    path = f"{UNIT}test_ci_test_plan.py"
    tests = {path: 'source = "async def test_view(chromium): pass"\n# chromium\n'}
    result = make_plan([path], tests, {}, full=False)
    assert not result["browser"]
    assert result["unit_tests"] == ["tests/unit/test_ci_test_plan.py"]
