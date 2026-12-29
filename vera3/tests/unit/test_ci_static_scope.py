"""Static-only releases retain the full background and recovery checks."""
from __future__ import annotations

import ast
import re
import runpy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
static_only = runpy.run_path(str(ROOT / "vera3/scripts/ci_static_scope.py"))["static_only"]


@pytest.mark.parametrize("paths", [
    ["vera3/docs/deploy-ops.md"],
    ["vera3/tests/integration/test_example_pg.py", "vera3/docs/ci.md"],
    ["vera3/tests/unit/test_screen_browser.py", "vera3/pytest.ini"],
    ["README.md", ".editorconfig", ".github/CODEOWNERS"],
])
def test_static_only_changes(paths):
    assert static_only(paths)


@pytest.mark.parametrize("path", [
    "vera3/shared/vera_shared/db/repo.py",
    "vera3/infra/migrations/101_example.sql",
    "vera3/services/dashboard/src/dashboard/console/static/css/main.css",
    "vera3/services/dashboard/src/dashboard/prompt.md",
    "vera3/scripts/ci_install.sh",
    "vera3/requirements.txt",
    "vera3/infra/.env",
    "unknown.config",
])
def test_mixed_or_runtime_changes_keep_tests(path):
    assert not static_only(["vera3/tests/unit/test_example.py", path])


def test_empty_diff_cannot_waive_tests():
    assert not static_only([])


def test_static_plan_overrides_only_quick_checks():
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
    jobs = workflow["jobs"]
    plan = next(step["run"] for step in jobs["docs"]["steps"] if step.get("id") == "scope")
    assert 'if [ "$static_only" = true ] && [ "$full" = false ]; then' in plan
    assert plan.index('static_only="$(') < plan.index('if ! quick=')
    assert '[ "$static_only" != true ]' in plan
    assert 'quick=\'{"unit":[],"browser":[]}\'' in plan
    assert "static_only != 'true'" in jobs["image-plan"]["if"]
    smoke = next(step for step in jobs["quality"]["steps"] if step.get("name", "").startswith("Monitor smoke"))
    assert "static_only != 'true'" in smoke["if"]
    assert "outputs.full == 'true'" in smoke["if"]
    assert "full-after-merge" not in jobs["deploy"]["needs"]
    assert "inputs.background != true" in jobs["deploy"]["if"]


def test_auto_release_and_workflow_agree_on_static_triggers():
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
    triggers = workflow[True]
    assert triggers["push"]["paths"] == triggers["pull_request"]["paths"]
    tree = ast.parse((ROOT / "vera3/shared/vera_shared/office/auto_release/config.py").read_text())
    rule = next(node for node in ast.walk(tree) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name) and node.func.id == "Rule"
                and isinstance(node.args[0], ast.Constant) and node.args[0].value == "muai")
    pattern = ast.literal_eval(next(item.value for item in rule.keywords if item.arg == "paths"))
    for path in ("README.md", "docs/guide.rst", "vera3/docs/deploy-ops.md",
                 ".github/CODEOWNERS", ".editorconfig", "pytest.ini", "ruff.toml"):
        assert re.fullmatch(pattern, path), path
        assert static_only([path]), path
    assert not re.fullmatch(pattern, "artwork/logo.png")
