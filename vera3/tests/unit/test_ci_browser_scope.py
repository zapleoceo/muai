from __future__ import annotations

import runpy
import subprocess
from pathlib import Path

import yaml

VERA = Path(__file__).resolve().parents[2]
needs_browser = runpy.run_path(str(VERA / "scripts" / "ci_browser_scope.py"))["needs_browser"]


def test_only_interface_changes_and_browser_test_diffs_need_chromium(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], text=True).strip()

    def commit(name: str, content: str) -> str:
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        git("add", name)
        git("commit", "-qm", name)
        return git("rev-parse", "HEAD")

    git("init", "-q")
    git("config", "user.name", "CI test")
    git("config", "user.email", "ci@example.invalid")
    base = commit("README.md", "test fixture")
    backend = commit("vera3/shared/vera_shared/room/task_take.py", "def choose(): pass")
    unit = commit("vera3/tests/unit/test_math.py", "def test_add(): assert 1 + 1 == 2")
    ui = commit("vera3/services/dashboard/src/dashboard/console/static/js/views/tasks.js", "let tasks;")
    browser = commit("vera3/tests/unit/test_display.py", "async def test_window(chromium): pass")
    git("rm", "-q", "vera3/tests/unit/test_display.py")
    git("commit", "-qm", "remove browser fixture")

    assert not needs_browser(base, backend)
    assert not needs_browser(backend, unit)
    assert needs_browser(unit, ui)
    assert needs_browser(ui, browser)
    assert needs_browser(browser, git("rev-parse", "HEAD"))


def test_workflow_requires_premerge_and_browser_scope():
    workflow = yaml.safe_load((VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    triggers = workflow[True]["pull_request"]["types"]  # YAML 1.1 reads `on` as a boolean.
    jobs = workflow["jobs"]
    assert "ready_for_review" in triggers
    assert "release/" in workflow["env"]["CI_PREMERGE"]
    assert "ready_for_review" in workflow["env"]["CI_PREMERGE"]
    assert jobs["test-shard"]["if"] == "needs.docs.outputs.full == 'true'"
    assert jobs["console-e2e"]["if"] == "needs.docs.outputs.full == 'true' && needs.docs.outputs.browser == 'true'"
    assert "needs.docs.outputs.tested == 'true'" in jobs["deploy"]["if"]
    assert "github.event_name == 'workflow_dispatch'" in jobs["deploy"]["if"]
