from __future__ import annotations

import runpy
import subprocess
from pathlib import Path

import pytest
import yaml

VERA = Path(__file__).resolve().parents[2]
scope = runpy.run_path(str(VERA / "scripts" / "ci_browser_scope.py"))
needs_browser = scope["needs_browser"]


@pytest.mark.parametrize("path", [
    ".github/workflows/deploy.yml",
    "vera3/services/dashboard/src/dashboard/app.py",
    "vera3/services/dashboard/src/dashboard/console/headers.py",
    "vera3/services/dashboard/src/dashboard/console/mount.py",
    "vera3/services/dashboard/src/dashboard/render.py",
    "vera3/scripts/ci_install.sh",
    "vera3/tests/unit/conftest.py",
    "vera3/tests/unit/console_kit.py",
])
def test_browser_bootstrap_and_shared_fixture_are_in_scope(path):
    assert scope["is_interface"](path)


def test_only_interface_changes_and_browser_test_diffs_need_chromium(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(VERA / "scripts"))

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
    base = commit("vera3/services/dashboard/src/dashboard/app.py",
                  "from vera_shared.timeutil import utc_naive_now")
    backend = commit("vera3/shared/vera_shared/room/task_take.py", "def choose(): pass")
    shared_ui = commit("vera3/shared/vera_shared/timeutil.py", "def utc_naive_now(): pass")
    unit = commit("vera3/tests/unit/test_fixture_generator.py",
                  "def test_example_source(): return 'async def test_example(chromium): pass'")
    ui = commit("vera3/services/dashboard/src/dashboard/console/static/js/views/tasks.js", "let tasks;")
    browser = commit("vera3/tests/unit/test_display.py", "async def test_window(chromium): pass")
    git("rm", "-q", "vera3/tests/unit/test_display.py")
    git("commit", "-qm", "remove browser fixture")

    assert not needs_browser(base, backend)
    assert needs_browser(backend, shared_ui)
    assert not needs_browser(shared_ui, unit)
    assert needs_browser(unit, ui)
    assert needs_browser(ui, browser)
    assert needs_browser(browser, git("rev-parse", "HEAD"))

    commit("vera3/services/dashboard/src/dashboard/console/prompt_review.py",
           "from vera_shared.llm.nightly_analyst import ask")
    commit("vera3/services/dashboard/src/dashboard/console/prompt_nightly.py",
           "from .prompt_review import ask")
    schedule = commit("vera3/services/dashboard/src/dashboard/background.py",
                      "from dashboard.console import prompt_nightly")
    nightly = commit("vera3/shared/vera_shared/llm/nightly_analyst.py", "async def ask(): pass")
    assert not needs_browser(schedule, nightly)
    for worker_module in ("prompt_review", "prompt_nightly"):
        ui_consumer = commit("vera3/services/dashboard/src/dashboard/console/routes.py",
                             f"from . import {worker_module}")
        shared_change = commit("vera3/shared/vera_shared/llm/nightly_analyst.py",
                               f"async def ask(): return {worker_module!r}")
        assert needs_browser(ui_consumer, shared_change)
    git("rm", "-q", "vera3/services/dashboard/src/dashboard/console/routes.py")
    git("commit", "-qm", "remove indirect UI consumer")
    ui_import = commit("vera3/services/dashboard/src/dashboard/console/pages.py",
                       "from vera_shared.llm.nightly_analyst import ask")
    changed_nightly = commit("vera3/shared/vera_shared/llm/nightly_analyst.py", "async def ask(): return None")
    assert needs_browser(ui_import, changed_nightly)
    selector = commit("vera3/scripts/ci_browser_scope.py", "WORKER_IMPORTERS = set()")
    assert not needs_browser(changed_nightly, selector)

    finance = "vera3/services/dashboard/src/dashboard/console/financier/"
    app = "vera3/services/dashboard/src/dashboard/app.py"
    startup = "from dashboard import background\nloops = background.specs()"
    commit(finance + "agent.py", "from dashboard.console.financier import resume")
    commit(app, startup)
    finance_worker = commit(finance + "card.py", "from dashboard.console.financier.service import DAILY_EVERY_S")
    resume = commit(finance + "resume.py", "async def poll_receipt(): pass")
    assert not needs_browser(finance_worker, resume)
    http_route = "vera3/services/dashboard/src/dashboard/console/report_api.py"
    for index, (path, source) in enumerate((
        (finance + "views/api.py", "from ..resume import Broker"),
        (finance + "views/api.py", 'from importlib import import_module\nBroker = import_module("..resume", __package__).Broker'),
        (http_route, "from .financier import resume"),
        (http_route, "from dashboard.console.financier.agent import broker_ask"),
    )):
        route = commit(path, source)
        revised = commit(finance + "resume.py", f"async def poll_receipt(): return {index}")
        assert needs_browser(route, revised)
        git("rm", path)
        git("commit", "-qm", "remove finance route fixture")
    scheduler_route = commit(app, startup + "\nask = background.financier.broker_ask")
    after_scheduler_route = commit(finance + "resume.py", "async def poll_receipt(): return 5")
    assert needs_browser(scheduler_route, after_scheduler_route)

    unit = "vera3/tests/unit/"
    Path("vera3/tests/ci_shard_timings.json").write_text("{}", encoding="utf-8")
    quick_base = commit(unit + "test_related_browser.py",
                        "from dashboard.console.financier import resume\ndef test_related(chromium): pass")
    commit(finance + "resume.py", "async def poll_receipt(): return 6")
    explicit = ("test_alpha_browser.py", "test_beta_browser.py", "test_gamma.py")
    for name in explicit:
        quick_head = commit(unit + name, "def test_changed(chromium): pass")
    assert set(scope["quick_tests"](quick_base, quick_head)["browser"]) == {f"tests/unit/{name}" for name in explicit}

    registry = "vera3/shared/vera_shared/llm/agent_registry.py"
    registry_source = "CATALOG = {'a': 1}\nasync def prepare_payload(): return 1\ndef _runtime(): return 1\n"
    commit("vera3/services/dashboard/src/dashboard/console/agents_screen.py",
           "from vera_shared.llm.agent_registry import CATALOG")
    registry_base = commit(registry, registry_source)
    payload_only = commit(registry, registry_source.replace("return 1", "return 2"))
    assert not needs_browser(registry_base, payload_only)
    catalog_change = commit(registry, registry_source.replace("'a': 1", "'a': 2"))
    assert needs_browser(payload_only, catalog_change)
    # Exact #1141 shape: a literal OPERATIONS plus changed bodies of the backend functions.
    exact = (registry_source + "OPERATIONS = {'x': ('a', 'b')}\n").replace("return 1", "return 3")
    exact_head = commit(registry, exact.replace("'a': 1", "'a': 2"))
    assert not needs_browser(catalog_change, exact_head)
    reordered = commit(registry, "async def prepare_payload(): return 3\ndef _runtime(): return 3\n"
                       "CATALOG = {'a': 2}\nOPERATIONS = {'x': ('a', 'b')}\n")
    assert needs_browser(exact_head, reordered)
    two_catalogs = "CATALOG = {'a': 1}\nCATALOG = {'a': 2}\nasync def prepare_payload(): return 3\ndef _runtime(): return 3\n"
    base_two = commit(registry, two_catalogs)
    swapped = commit(registry, "CATALOG = {'a': 2}\nCATALOG = {'a': 1}\nasync def prepare_payload(): return 3\ndef _runtime(): return 3\n")
    assert needs_browser(base_two, swapped)
    contract = commit(registry, two_catalogs.replace("prepare_payload()", "prepare_payload(x)"))
    assert needs_browser(base_two, contract)
    unknown_symbol = commit(registry, registry_source + "def get_agent(): pass\n")
    assert needs_browser(catalog_change, unknown_symbol)

    # Server-side PM selection: bodies of functions stay backend, anything that can reach the UI does not.
    office_pm = "vera3/services/dashboard/src/dashboard/console/office_pm.py"
    fit = "vera3/shared/vera_shared/office/pm_model_fit.py"
    commit("vera3/services/dashboard/src/dashboard/console/pm_brief.py", "from vera_shared.office import pm_model_fit")
    pm_source = "from x import y\nCLASSES = {'a': 1}\nasync def executor(db): return 1\n"
    pm_base = commit(office_pm, pm_source)
    pm_body = commit(office_pm, pm_source.replace("return 1", "return 2"))
    assert not needs_browser(pm_base, pm_body)
    fit_base = commit(fit, pm_source)
    fit_body = commit(fit, pm_source.replace("return 1", "return 2"))
    assert not needs_browser(fit_base, fit_body)
    fit_const = commit(fit, pm_source.replace("'a': 1", "'a': 2"))
    assert needs_browser(fit_body, fit_const)
    pm_const = commit(office_pm, pm_source.replace("'a': 1", "'a': 2"))
    assert needs_browser(pm_body, pm_const)
    pm_args = commit(office_pm, pm_source.replace("executor(db)", "executor(db, extra)"))
    assert needs_browser(pm_const, pm_args)
    pm_import = commit(office_pm, pm_source + "def added(): pass\n")
    assert needs_browser(pm_args, pm_import)
    ui_view = commit("vera3/services/dashboard/src/dashboard/console/pages.py", "def page(): return 1")
    ui_counter = commit("vera3/services/dashboard/src/dashboard/console/pages.py", "def page(): return 2")
    assert needs_browser(ui_view, ui_counter)
    mixed_base = commit(office_pm, pm_source)
    Path("vera3/services/dashboard/src/dashboard/console/pages.py").write_text("def page(): return 3", encoding="utf-8")
    Path(office_pm).write_text(pm_source.replace("return 1", "return 9"), encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "mixed")
    assert needs_browser(mixed_base, git("rev-parse", "HEAD"))

    run = subprocess.run

    def fail_git_show(command, **kwargs):
        if command[:2] == ["git", "show"]:
            return subprocess.CompletedProcess(command, 128)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_git_show)
    with pytest.raises(RuntimeError, match="Cannot read the changed test"):
        needs_browser(ui, browser)


def test_workflow_requires_premerge_and_browser_scope():
    workflow = yaml.safe_load((VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    triggers = workflow[True]["pull_request"]["types"]  # YAML 1.1 reads `on` as a boolean.
    jobs = workflow["jobs"]
    assert "ready_for_review" in triggers
    assert "release/" in workflow["env"]["CI_PREMERGE"]
    assert "ready_for_review" in workflow["env"]["CI_PREMERGE"]
    assert jobs["test-shard"]["if"] == "needs.docs.outputs.full == 'true'"
    browser = jobs["console-e2e"]["if"]
    assert "needs.docs.outputs.browser == 'true'" in browser
    assert "needs.docs.outputs.full == 'true' && needs.collect.result == 'success'" in browser
    assert "github.event_name == 'pull_request' && needs.docs.outputs.full != 'true'" in browser
    assert "toJSON(fromJSON(needs.docs.outputs.quick).unit) != '[]'" in jobs["test"]["if"]
    assert "needs.docs.outputs.tested == 'true'" in jobs["deploy"]["if"]
    assert "github.event_name == 'workflow_dispatch'" in jobs["deploy"]["if"]
    assert "recovery_base" in workflow[True]["workflow_dispatch"]["inputs"]
    plan = next(step["run"] for step in jobs["docs"]["steps"] if step.get("id") == "scope")
    assert "--recovery-base" in plan and '"$BASE" "$CI_HEAD"' in plan
    assert 'if ! quick="$(python3 vera3/scripts/ci_browser_scope.py --quick' in plan
    assert '"incomplete":true' in plan
    assert 'if [ "$full" = true ] || [ "$browser_unknown" = true ]; then full_browser=true; fi' in plan
    verify = next(step for step in jobs["console-e2e"]["steps"] if step.get("name") == "Verify affected tests were selected")
    assert ".incomplete == true" in verify["if"] and "exit 1" in verify["run"]
