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

    # Only existing private watchdog helpers are exempt, and only along the scheduled call chain.
    dashboard = "vera3/services/dashboard/src/dashboard/"
    watchdog = dashboard + "absent_responsible.py"
    commit(app, startup)
    commit(dashboard + "background.py", "from dashboard import watchdog_loop")
    commit(dashboard + "watchdog_loop.py", "from .absent_responsible import replace_absent")
    pm_source = "OPERATIONS = {'replace': 1}\nasync def _successor(db): return 1\n"
    pm_base = commit(watchdog, pm_source)
    pm_body = commit(watchdog, pm_source.replace("return 1", "return 2"))
    assert not needs_browser(pm_base, pm_body)

    # The registry's special constant is not privileged in the watchdog.
    pm_const = commit(watchdog, pm_source.replace("'replace': 1", "'replace': 2"))
    assert needs_browser(pm_body, pm_const)
    pm_signature = commit(watchdog, pm_source.replace("_successor(db)", "_successor(db, extra)"))
    assert needs_browser(pm_const, pm_signature)
    pm_import = commit(watchdog, "import os\n" + pm_source)
    assert needs_browser(pm_signature, pm_import)
    pm_helper = commit(watchdog, pm_source + "def new_helper(): pass\n")
    assert needs_browser(pm_import, pm_helper)

    # Check consumers already present in both revisions, not only paths in the current diff.
    commit(watchdog, pm_source)
    for index, (path, contents) in enumerate((
        (http_route, "from ..absent_responsible import replace_absent"),
        (http_route, 'from importlib import import_module\nloop = import_module("dashboard.watchdog_loop")'),
        (http_route, "import dashboard as d\nrun = d.watchdog_loop.tick"),
        ("vera3/shared/vera_shared/office/pm_web.py", "from dashboard.watchdog_loop import run"),
        (app, startup + "\nrun = background.watchdog_loop.tick"),
    )):
        consumer = commit(path, contents)
        body = commit(watchdog, pm_source.replace("return 1", f"return {index + 10}"))
        assert needs_browser(consumer, body)
        if path == app:
            commit(app, startup)
        else:
            git("rm", path)
            git("commit", "-qm", "remove watchdog consumer")

    office_pm = dashboard + "console/office_pm.py"
    commit(dashboard + "console/studio_tasks.py", "from .office_pm import required")
    mixed = commit(office_pm, "async def required(db): return 1")
    mixed_body = commit(office_pm, "async def required(db): return 2")
    assert needs_browser(mixed, mixed_body)

    run = subprocess.run

    def fail_git_show(command, **kwargs):
        if command[:2] == ["git", "show"]:
            return subprocess.CompletedProcess(command, 128)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail_git_show)
    with pytest.raises(RuntimeError, match="Cannot read the changed test"):
        needs_browser(ui, browser)


def test_workflow_requires_premerge_and_browser_scope():
    directory = VERA.parent / ".github/workflows"
    workflow = yaml.safe_load((directory / "deploy.yml").read_text(encoding="utf-8"))
    dispatcher = yaml.safe_load((directory / "start-full-tests.yml").read_text(encoding="utf-8"))
    triggers = workflow[True]["pull_request"]["types"]  # YAML 1.1 reads `on` as a boolean.
    jobs = workflow["jobs"]
    assert "ready_for_review" in triggers
    assert workflow["env"]["CI_BACKGROUND"] == "${{ inputs.background == true }}"
    run = next(step for step in dispatcher["jobs"]["full-tests"]["steps"] if step.get("id") == "full")["run"]
    assert "-f background=true -f affected_browser_only=true" in run
    assert workflow[True]["workflow_dispatch"]["inputs"]["affected_browser_only"]["default"] is False
    assert "CI_PREMERGE" not in workflow["env"]  # no pull request runs the full suite
    assert "postgres" in jobs["test"]["services"]
    assert jobs["test-shard"]["if"] == "needs.docs.outputs.full == 'true'"
    browser = jobs["console-e2e"]["if"]
    assert "needs.docs.outputs.browser == 'true'" in browser
    assert "needs.docs.outputs.full == 'true'\n" in browser or "needs.docs.outputs.full == 'true' ||" in browser
    assert "github.event_name == 'pull_request' && needs.docs.outputs.full != 'true'" in browser
    assert "toJSON(fromJSON(needs.docs.outputs.quick).unit) != '[]'" in jobs["test"]["if"]
    assert "needs.docs.outputs.tested == 'true'" in jobs["deploy"]["if"]
    assert "github.event_name == 'workflow_dispatch'" in jobs["deploy"]["if"]
    assert "recovery_base" in workflow[True]["workflow_dispatch"]["inputs"]
    plan = next(step["run"] for step in jobs["docs"]["steps"] if step.get("id") == "scope")
    assert "--recovery-base" in plan and '"$BASE" "$CI_HEAD"' in plan
    assert 'if ! quick="$(python3 vera3/scripts/ci_browser_scope.py --quick' in plan
    assert '"incomplete":true' in plan
    assert '--release "$BASE" "$CI_HEAD"' in plan
    assert 'if [ "$full" = true ] || [ "$CI_EVENT" = push ]; then full_browser=true; fi' in plan
    assert not any(step.get("name") == "Docs name-sync" for step in jobs["docs"]["steps"])
    assert "--release" not in next(step["run"] for step in jobs["docs"]["steps"] if step.get("id") == "base")
    verify = next(step for step in jobs["console-e2e"]["steps"] if step.get("name") == "Verify affected tests were selected")
    assert ".incomplete == true" in verify["if"] and "exit 1" in verify["run"]


def test_release_screen_scope_is_exact_and_unknown_scope_retains_full(monkeypatch):
    select = scope["release_browser_plan"]
    css = scope["_STATIC"] + "css/kanban.css"
    paths = [css, "vera3/docs/console.md"]
    monkeypatch.setitem(select.__globals__, "_changed", lambda *_: paths)
    monkeypatch.setitem(select.__globals__, "_existing_asset", lambda *_: True)
    monkeypatch.chdir(VERA.parent)
    selected = select("base", "head")
    assert selected["profile"].startswith("affected-") and selected["visual_candidate"]
    assert set(selected["browser"]) == {"tests/unit/" + name for name in scope["_SCREEN_TESTS"]["kanban.css"]}
    paths.reverse()
    assert select("base", "head") == selected
    paths.append(scope["_STATIC"] + "css/office-route.css")
    assert select("base", "head")["profile"] != selected["profile"]
    paths.append(scope["_STATIC"] + "css/controls.css")
    assert select("base", "head") == {"profile": "browser", "browser": []}


@pytest.mark.parametrize(("asset", "covered"), [
    ("js/views/broker-requests.js", "test_console_broker_requests_timer_browser.py"),
    ("js/views/finance-overview.js", "test_finance_figures_browser.py"),
    ("js/views/agent-access.js", "test_console_agent_matrix_browser.py"),
    ("js/views/studio-policies.js", "test_console_studio_policy_browser.py"),
    ("js/views/office-projects.js", "test_office_projects_browser.py"),
    ("js/views/office-project-chats.js", "test_office_projects_browser.py"),
    ("js/views/office-journal.js", "test_console_office_journal_browser.py"),
    ("js/views/vera-wiki.js", "test_console_wiki_browser.py"),
    ("js/views/vera-people.js", "test_console_people_map_browser.py"),
])
def test_release_scope_covers_named_screen_family(asset, covered, monkeypatch):
    select = scope["release_browser_plan"]
    monkeypatch.chdir(VERA.parent)
    monkeypatch.setitem(select.__globals__, "_changed", lambda *_: [scope["_STATIC"] + asset])
    monkeypatch.setitem(select.__globals__, "_existing_asset", lambda *_: True)
    result = select("base", "head")
    assert result["profile"].startswith("affected-")
    assert "tests/unit/" + covered in result["browser"]


@pytest.mark.parametrize(("asset", "covered"), [
    ("js/views/agents-screen.js", (
        "test_console_staff_roles_browser.py",
        "test_console_live_state_browser.py::test_background_agents_refresh_keeps_filters_and_scroll",
        "test_console_section_touch_browser.py::test_touch_controls_in_sections",
        "test_console_browser.py::test_agent_form_keeps_active_state_when_the_model_catalog_fails",
    )),
    ("css/agent-access.css", (
        "test_console_agent_matrix_browser.py",
        "test_console_section_touch_browser.py::test_touch_controls_in_sections",
    )),
    ("js/views/finance.js", (
        "test_finance_centres_browser.py", "test_finance_poster_browser.py", "test_finance_section_browser.py",
        "test_console_static_version.py",
    )),
    ("js/views/kanban.js", ("test_console_column_time_browser.py", "test_console_wait_columns_browser.py",
                            "test_console_drag_browser.py", "test_console_task_actions_browser.py",
                            "test_console_browser.py::test_board_live_titles_age_and_reorder_keep_the_right_action")),
    ("js/views/inbox-item.js", ("test_inbox_browser.py", "test_inbox_problems_browser.py")),
])
def test_quick_scope_keeps_screen_regressions_and_named_cases(asset, covered, monkeypatch):
    select = scope["quick_tests"]
    monkeypatch.chdir(VERA.parent)
    monkeypatch.syspath_prepend(str(VERA / "scripts"))
    monkeypatch.setitem(select.__globals__, "_changed", lambda *_: [scope["_STATIC"] + asset])
    browser = select("base", "head")["browser"]
    expected = {"tests/unit/" + name for name in covered}
    assert expected <= set(browser)
    assert len(browser) == len(set(browser))
    assert "tests/unit/test_console_browser.py" not in browser  # retain scoped cases, not the whole multi-screen suite
    assert scope["SMOKE_FALLBACK"].removeprefix("vera3/") not in browser
    if asset == "js/views/inbox-item.js":
        assert set(browser) == expected
        # Quick ownership alone cannot certify a selective release.
        release = scope["release_browser_plan"]
        monkeypatch.setitem(release.__globals__, "_existing_asset", lambda *_: True)
        assert release("base", "head") == {"profile": "browser", "browser": []}


def test_quick_scope_keeps_explicit_files_and_caps_unmapped_fallback(tmp_path, monkeypatch):
    select = scope["quick_tests"]
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(VERA / "scripts"))
    unit = Path("vera3/tests/unit")
    unit.mkdir(parents=True)
    Path("vera3/tests/ci_shard_timings.json").write_text("{}", encoding="utf-8")
    sources = {
        "test_multi_browser.py": "def test_own(chromium): pass\ndef test_other(chromium): pass",
        "test_mapped_browser.py": "def test_mapped(chromium): pass",
        "test_renamed_browser.py": "def test_replacement(chromium): pass",
        **{f"test_{name}_browser.py": "def test_related(chromium): return 'unknown.js'"
           for name in ("alpha", "beta", "gamma")},
        "test_unit.py": "def test_unit(): pass",
    }
    for name, source in sources.items():
        (unit / name).write_text(source, encoding="utf-8")
    known = scope["_STATIC"] + "js/views/example.js"
    unknown = scope["_STATIC"] + "js/views/unknown.js"
    owned = ("test_multi_browser.py::test_own", "test_mapped_browser.py",
             "test_renamed_browser.py::test_old_name", "test_missing_browser.py")
    monkeypatch.setitem(select.__globals__, "_screen_tests", lambda path: owned if path == known else None)
    changed = [known, unknown, (unit / "test_multi_browser.py").as_posix(), (unit / "test_unit.py").as_posix()]
    monkeypatch.setitem(select.__globals__, "_changed", lambda *_: changed)
    result = select("base", "head")
    assert set(result["browser"]) == {
        "tests/unit/test_multi_browser.py",  # explicitly changed whole file supersedes its mapped case
        "tests/unit/test_mapped_browser.py",
        "tests/unit/test_renamed_browser.py",  # missing case falls back to the existing whole test
        "tests/unit/test_alpha_browser.py",  # exactly one ranked fallback, because one explicit browser file
    }
    assert result["unit"] == ["tests/unit/test_unit.py"]
    changed[:] = [unknown]
    assert select("base", "head")["browser"] == [
        "tests/unit/test_alpha_browser.py", "tests/unit/test_beta_browser.py",
    ]
    changed[:] = [unknown.replace("unknown.js", "unrelated.js")]
    assert select("base", "head")["browser"] == ["tests/unit/test_console_gestures.py"]


def test_quick_check_takes_the_affected_postgres_tests(tmp_path, monkeypatch):
    for folder, name, text in (("integration", "test_migration_chain_pg", ""), ("integration", "test_quota_pg",
                               "from vera_shared.office import batches\n"), ("pg", "test_other_pg", "")):
        file = tmp_path / "vera3/tests" / folder / f"{name}.py"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(VERA / "scripts"))
    select = scope["_postgres_tests"]
    every = ["tests/integration/test_migration_chain_pg.py", "tests/integration/test_quota_pg.py",
             "tests/pg/test_other_pg.py"]
    assert select(["vera3/shared/vera_shared/office/batches.py"], {}) == every
    assert select(["vera3/infra/migrations/999_x.sql"], {}) == every
    assert select(["vera3/tests/integration/test_quota_pg.py"], {}) == ["tests/integration/test_quota_pg.py"]
    assert select(["vera3/docs/x.md"], {}) == []


def test_quick_check_reaches_tests_through_imports_and_takes_the_guards(tmp_path, monkeypatch):
    files = {"vera3/shared/vera_shared/low.py": "", "vera3/shared/vera_shared/high.py": "from vera_shared import low\n",
             "vera3/tests/unit/test_far.py": "from vera_shared import high\n",
             "vera3/tests/unit/test_docs_index.py": "", "vera3/tests/unit/test_alien.py": ""}
    for name, text in files.items():
        file = tmp_path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(VERA / "scripts"))
    tests = {name: text for name, text in files.items() if "/tests/" in name}
    assert scope["_chain_and_guards"](["vera3/shared/vera_shared/low.py"], tests) == [
        "vera3/tests/unit/test_far.py", "vera3/tests/unit/test_docs_index.py"]


def test_a_console_change_runs_the_tests_of_its_screen(tmp_path, monkeypatch):
    static = tmp_path / "static"
    files = {
        "index.html": '<link href="css/tokens.css">',
        "js/apps.js": 'const flowsView = lazy(() => import("./views/flows.js"), "flowsView", "flows");\n'
                      'const APPS = [["flows", "Процессы", "links", flowsView]];\n',
        "js/main.js": 'import "./api.js";\nimport "./dom.js";\n',
        "js/api.js": "export const api = {\n};\n",
        "js/dom.js": "",
        "js/views/flows.js": 'import "./flow-part.js";\nimport "../dom.js";\n',
        "js/views/flow-part.js": "",
        "css/flows.css": "",
        "css/tokens.css": "",
    }
    for name, text in files.items():
        (static / name).parent.mkdir(parents=True, exist_ok=True)
        (static / name).write_text(text, encoding="utf-8")

    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "CI test")
    git("config", "user.email", "ci@example.invalid")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (static / "js/api.js").write_text("export const api = {\n  flows: 1,\n};\n", encoding="utf-8")
    git("commit", "-qam", "new request")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(VERA / "scripts"))
    from ci_screen_tests import screen_tests

    tests = {"test_flows.py": 'page.goto(url + "#flows")', "test_other.py": 'page.goto(url + "#other")'}

    def select(*names: str, explicit=lambda path: None) -> list[str] | None:
        return screen_tests(base, "HEAD", ["static/" + name for name in names], "static/", tests, explicit)

    for asset in ("js/views/flows.js", "js/views/flow-part.js", "css/flows.css"):
        assert select(asset) == ["test_flows.py"], asset
    assert select("js/api.js", "js/views/flows.js") == ["test_flows.py"]
    for shared in ("js/api.js", "js/dom.js", "css/tokens.css", "js/views/unknown.js"):
        assert select(shared) is None, shared
    assert select("js/dom.js", explicit=lambda path: ("test_dom.py",)) == ["vera3/tests/unit/test_dom.py"]


def test_the_workflow_takes_the_browser_width_from_the_selection():
    jobs = yaml.safe_load((VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))["jobs"]
    scope = next(step["run"] for step in jobs["docs"]["steps"] if step.get("id") == "scope")
    assert "full_browser" in scope and "console/static" not in scope
    assert "needs.docs.outputs.browser_parts" in jobs["console-e2e"]["strategy"]["matrix"]["shard"]
    run = next(step for step in jobs["console-e2e"]["steps"] if step.get("name") == "Run affected Chromium tests")
    assert "strategy.job-total" in run["env"]["PYTEST_SHARD"]


def test_a_large_quick_selection_is_split_between_two_machines():
    jobs = yaml.safe_load((VERA.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))["jobs"]
    assert jobs["docs"]["outputs"]["quick_parts"] == "${{ steps.scope.outputs.quick_parts }}"
    assert "quick_parts" in jobs["test"]["strategy"]["matrix"]["part"]
    run = next(step for step in jobs["test"]["steps"] if step.get("name") == "Run affected unit tests")
    assert "strategy.job-total" in run["env"]["PYTEST_SHARD"]
