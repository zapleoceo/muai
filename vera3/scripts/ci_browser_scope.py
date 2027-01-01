"""Report whether a Git diff changes the console interface or its browser tests."""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import subprocess
import sys
from importlib.util import resolve_name
from pathlib import Path, PurePosixPath

DASHBOARD = "vera3/services/dashboard/"
FINANCIER = Path(DASHBOARD, "src/dashboard/console/financier")
FINANCE_RESUME = FINANCIER / "resume.py"
FINANCE_PACKAGE = "dashboard.console.financier"
FINANCE_WORKERS = {
    "dashboard.background",
    "dashboard.pult_worker",
    "dashboard.console.finance.service",
    *(f"{FINANCE_PACKAGE}.{name}" for name in (
        "agent", "backlog", "engine_role", "event_review", "gate", "passes", "resume", "review", "service",
    )),
}
FINANCE_BOUNDARY = {
    "dashboard.app": {"dashboard.background", "dashboard.background.specs", "dashboard.background.runs_in_console"},
    f"{FINANCE_PACKAGE}.card": {f"{FINANCE_PACKAGE}.service.DAILY_EVERY_S"},
    f"{FINANCE_PACKAGE}.review_propose": {f"{FINANCE_PACKAGE}.gate.UNDONE"},
    "dashboard.console.prompt_code_rules": {
        f"{FINANCE_PACKAGE}.agent.GOOD", f"{FINANCE_PACKAGE}.agent.PROTOCOL",
        f"{FINANCE_PACKAGE}.event_review._PROMPT",
    },
}
# The background module registers scheduled callbacks even when imported by the web app.
WORKER_CALLERS = {
    "dashboard.console.prompt_review": "dashboard/console/prompt_nightly.py",
    "dashboard.console.prompt_nightly": "dashboard/background.py",
}
WORKER_IMPORTER = "dashboard/console/prompt_review.py"
AGENT_REGISTRY = "vera3/shared/vera_shared/llm/agent_registry.py"
PM_WATCHDOG = DASHBOARD + "src/dashboard/absent_responsible.py"
# The watchdog reaches the app only through the background lifecycle.
WATCHDOG_WORKERS = {"dashboard.absent_responsible", "dashboard.watchdog_loop", "dashboard.background", "dashboard.*"}
WATCHDOG_BOUNDARY = {
    "dashboard.app": FINANCE_BOUNDARY["dashboard.app"],
    "dashboard.pult_worker": {"dashboard.background", "dashboard.background.specs"},
}
BACKEND_SYMBOLS = {
    AGENT_REGISTRY: {"prepare_payload", "_runtime", "_replace_first"},
    PM_WATCHDOG: {"_successor", "_clear_wait_pin"},
}
RESERVED_OPERATIONS = "OPERATIONS"
BROWSER_CONFIG = {
    ".github/workflows/deploy.yml",
    "vera3/scripts/ci_install.sh",
    "vera3/scripts/ci_constraints.txt",
    "vera3/shared/constraints/default.txt",
    "vera3/tests/ci_shard.py",
    "vera3/tests/conftest.py",
    "vera3/tests/unit/console_kit.py",
    "vera3/tests/unit/conftest.py",
}
SMOKE_FALLBACK = "vera3/tests/unit/test_console_gestures.py"


def is_interface(path: str) -> bool:
    return path.startswith(DASHBOARD) or path in BROWSER_CONFIG


def finance_resume_reaches_interface() -> bool:
    """Keep Chromium when code crosses into the finance worker chain."""
    return _worker_reaches_interface(
        (Path(DASHBOARD, "src"),), FINANCE_WORKERS, FINANCE_BOUNDARY, FINANCE_PACKAGE)


def _worker_reaches_interface(roots: tuple[Path, ...], workers: set[str],
                              boundary: dict[str, set[str]], package_prefix: str = "") -> bool:
    from affected_tests import module_name

    for file in (file for root in roots for file in root.rglob("*.py")):
        module = module_name(file.as_posix())
        if module in workers:
            continue
        package = module if file.name == "__init__.py" else module.rpartition(".")[0]
        try:
            names = finance_imports(file.read_text(encoding="utf-8"), package)
        except (ImportError, SyntaxError):
            return True
        for name in names - boundary.get(module, set()):
            if (package_prefix and name in (package_prefix, f"{package_prefix}.*")) or any(
                name == worker or name.startswith(worker + ".") for worker in workers
            ):
                return True
    return False


def finance_imports(source: str, package: str) -> set[str]:
    names: set[str] = set()
    tree = ast.parse(source)
    scheduler_aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
            for alias in node.names:
                if alias.name == "dashboard":
                    names.add("dashboard.*")
                if alias.name == "dashboard.background":
                    if alias.asname:
                        scheduler_aliases.add(alias.asname)
                    else:
                        names.add("dashboard.background.*")
        elif isinstance(node, ast.ImportFrom):
            parent = resolve_name("." * node.level + (node.module or ""), package)
            names.update(f"{parent}.{alias.name}" for alias in node.names)
            if parent == "dashboard":
                scheduler_aliases.update(alias.asname or alias.name for alias in node.names if alias.name == "background")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            name = node.value.replace(":", ".")
            if all(part.isidentifier() for part in name.lstrip(".").split(".")):
                resolved = resolve_name(name, package) if name.startswith(".") and package else name
                names.add("dashboard.background.*" if resolved == "dashboard.background" else resolved)
    if scheduler_aliases:
        uses = {node.value: node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name) and node.value.id in scheduler_aliases}
        names.update(f"dashboard.background.{uses.get(node, '*')}" for node in ast.walk(tree)
                     if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in scheduler_aliases)
    return names


def _is_operations(node: ast.stmt) -> bool:
    """A literal assignment to the reserved server-side OPERATIONS name."""
    if isinstance(node, ast.Assign):
        targets, value = node.targets, node.value
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        targets, value = [node.target], node.value
    else:
        return False
    if not (len(targets) == 1 and isinstance(targets[0], ast.Name) and targets[0].id == RESERVED_OPERATIONS):
        return False
    try:
        ast.literal_eval(value)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False
    return True


def _top_level(source: bytes, backend: set[str], *, registry: bool = False) -> list[str]:
    """Ordered AST dumps of significant top-level statements.

    Backend functions keep only their contract (name, decorators, arguments, returns), and
    only the agent registry may ignore a single literal OPERATIONS assignment.
    """
    body = [node for node in ast.parse(source).body
            if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))]  # docstring
    operations = [node for node in body if _is_operations(node)] if registry else []
    items = []
    for node in body:
        if len(operations) == 1 and node is operations[0]:
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in backend:
            node = copy.copy(node)
            node.body = [ast.Pass()]
        items.append(ast.dump(node))
    return items


def only_backend_symbols_changed(path: str, base: str, head: str) -> bool:
    """True when a boundary module differs from base only inside its backend-only code."""
    backend = BACKEND_SYMBOLS.get(path)
    if not backend:
        return False
    sources = []
    for revision in (base, head):
        shown = subprocess.run(["git", "show", f"{revision}:{path}"], capture_output=True, check=False)
        if shown.returncode != 0:
            return False
        sources.append(shown.stdout)
    try:
        before, after = (_top_level(source, backend, registry=path == AGENT_REGISTRY) for source in sources)
    except SyntaxError:
        return False
    return before == after


def changes_dashboard_import(paths: list[str], base: str = "", head: str = "") -> bool:
    """Identify changed shared modules that dashboard code imports."""
    from affected_tests import module_name, references

    if base and head:
        paths = [path for path in paths if not only_backend_symbols_changed(path, base, head)]
    modules = {module_name(path) for path in paths if path.startswith("vera3/shared/vera_shared/")} - {""}
    source = Path(DASHBOARD, "src")
    if not modules:
        return False
    imports = {
        file.relative_to(source).as_posix(): references(file.read_text(encoding="utf-8"))
        for file in source.rglob("*.py")
    }
    if any(refs & modules for path, refs in imports.items() if path != WORKER_IMPORTER):
        return True
    if not imports.get(WORKER_IMPORTER, set()) & modules:
        return False
    # A new consumer outside the scheduled chain makes the worker exemption unsafe.
    for module, worker_caller in WORKER_CALLERS.items():
        relative_name = module.rsplit(".", 1)[-1]
        for path, refs in imports.items():
            if path != worker_caller and (
                module in refs or any(ref.startswith(".") and ref.endswith("." + relative_name) for ref in refs)
            ):
                return True
    return False


def uses_chromium(source: bytes) -> bool:
    """Recognize real fixtures and imports, ignoring mentions in test data."""
    if b"chromium" not in source and b"playwright" not in source:
        return False
    try:
        nodes = ast.walk(ast.parse(source))
    except SyntaxError:
        return True
    return any((isinstance(node, ast.arg) and node.arg == "chromium")
               or (isinstance(node, ast.Name) and node.id == "chromium")
               or (isinstance(node, ast.Attribute) and node.attr == "chromium")
               or (isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "playwright")
               or (isinstance(node, ast.alias) and node.name.split(".")[0] == "playwright") for node in nodes)


def _changed(base: str, head: str) -> list[str]:
    diff = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"])
    return diff.decode("utf-8", errors="surrogateescape").rstrip("\0").split("\0")


def _pm_watchdog_backend(path: str, base: str, head: str) -> bool:
    return (path == PM_WATCHDOG and only_backend_symbols_changed(path, base, head)
            and not _worker_reaches_interface((Path(DASHBOARD, "src"), Path("vera3/shared")),
                                              WATCHDOG_WORKERS, WATCHDOG_BOUNDARY))


def needs_browser(base: str, head: str) -> bool:
    """Use both revisions so renaming or deleting a browser test still runs its suite."""
    changed = _changed(base, head)
    for path in changed:
        if (is_interface(path) and (path != FINANCE_RESUME.as_posix() or finance_resume_reaches_interface())
                and not _pm_watchdog_backend(path, base, head)):
            return True
        name = PurePosixPath(path)
        if name.parent.as_posix() != "vera3/tests/unit" or not name.match("test_*.py"):
            continue
        if name.name.endswith("_browser.py"):
            return True
        readable = False
        for revision in (head, base):
            source = subprocess.run(["git", "show", f"{revision}:{path}"], capture_output=True, check=False)
            if source.returncode != 0:
                continue
            readable = True
            if uses_chromium(source.stdout):
                return True
        if not readable:
            raise RuntimeError(f"Cannot read the changed test {path} on either revision")
    return changes_dashboard_import(changed, base, head)


def quick_tests(base: str, head: str) -> dict:
    """Select related unit tests and the browser tests of the changed screens."""
    from affected_tests import BROWSER, ranked
    from ci_screen_tests import screen_tests

    changed = _changed(base, head)
    tests = {}
    browser_files = set()
    for file in Path("vera3/tests/unit").glob("test_*.py"):
        source = file.read_bytes()
        path = file.as_posix()
        tests[path] = source.decode("utf-8")
        if file.name.endswith("_browser.py") or BROWSER.search(tests[path]) or uses_chromium(source):
            browser_files.add(path)
    timings = json.loads(Path("vera3/tests/ci_shard_timings.json").read_text(encoding="utf-8"))
    matches = ranked(changed, tests, timings)
    browser_matches = [path for path in matches if path in browser_files]
    explicit = [path for path in browser_matches if path in changed]
    mapped, unmapped = _quick_owned(changed, tests, browser_files)
    budget = max(0, 2 - len(explicit))
    related = [path for path in browser_matches if path not in explicit][:budget]
    # Preserve ranked guards (e.g. static build/cache checks). A mapped case
    # replaces a whole-file heuristic on its screen, not an explicitly changed test.
    scoped = {path.split("::", 1)[0] for path in mapped if "::" in path}
    related = [path for path in related if path not in scoped]
    if mapped and unmapped and budget:
        fallback = ranked(unmapped, {path: tests[path] for path in browser_files}, timings)
        # Mixed diffs also keep a bounded heuristic for the unowned changes.
        related += [path for path in fallback if path not in explicit and path not in mapped][:budget]
    screens = screen_tests(base, head, changed, _STATIC, {path: tests[path] for path in browser_files},
                           lambda path: (_screen_tests(path) or ()) + _QUICK_EXTRA.get(path.removeprefix(_STATIC), ()))
    # A named case keeps its large multi-screen file out here too.
    owners = [path for path in screens or [] if "::" in path or path not in scoped]
    selected = list(dict.fromkeys(explicit + mapped + related + owners))
    whole = {path for path in selected if "::" not in path}
    browser = [path for path in selected if "::" not in path or path.split("::", 1)[0] not in whole]
    unit = [path for path in matches if path not in browser_files]
    # A changed test runs in its own pull request, however many there are.
    unit = unit[:24] + [path for path in unit[24:] if path in changed]
    unit += [path for path in _chain_and_guards(changed, tests) if path not in browser_files and path not in unit]
    return {
        "unit": [path.removeprefix("vera3/") for path in unit] + _postgres_tests(changed, timings),
        "browser": [path.removeprefix("vera3/") for path in browser]
        or [SMOKE_FALLBACK.removeprefix("vera3/")],
        "full_browser": screens is None or len(browser) > BROWSER_LIMIT,
        "browser_parts": list(range(1, min(BROWSER_MACHINES, -(-len(browser) // BROWSER_FILES) or 1) + 1)),
    }


CHAIN_STEPS, CHAIN_FILES = 3, 150
# Agent screens take near a minute a file (22 files ran 20 minutes of machine time), so six files a machine.
BROWSER_FILES, BROWSER_MACHINES, BROWSER_LIMIT = 6, 6, 48


def _chain_and_guards(changed: list[str], tests: dict[str, str]) -> list[str]:
    """Unit tests up to three imports away from changed server code, then the shared guards.

    #1305 broke tests that reach the changed module through one or two others; the guards scan the
    whole repository and no import names them."""
    from affected_tests import GUARDS, distances, links

    far: dict[str, int] = {}
    server = [path for path in changed
              if path.startswith(("vera3/shared/", "vera3/services/")) and path.endswith(".py")]
    if server:
        listed = subprocess.check_output(["git", "ls-files", "-z", "--", "vera3"]).decode().split("\0")
        sources = {path: Path(path).read_text(encoding="utf-8", errors="replace")
                   for path in listed if path.endswith(".py") and Path(path).is_file()}
        users: dict[str, set[str]] = {}
        for path, used in links(sources, changed).items():
            for other in used:
                users.setdefault(other, set()).add(path)
        far = distances(server, users)
    near = sorted((path for path in tests if 0 < far.get(path, 0) <= CHAIN_STEPS), key=lambda p: (far[p], p))
    guards = [path for path in GUARDS if path in tests]
    return list(dict.fromkeys(near[:CHAIN_FILES] + guards))


def _postgres_tests(changed: list[str], timings: dict[str, float]) -> list[str]:
    """Every Postgres test when server code or a migration changed, otherwise the changed tests.

    Picking by imports is no use here: #1280 broke a test that reaches the changed file through a
    chain, and such chains reach 147 of the 159 files."""
    from affected_tests import ranked

    tests = {file.as_posix(): file.read_text(encoding="utf-8")
             for folder in ("integration", "pg") for file in Path("vera3/tests", folder).rglob("test_*.py")}
    server = any(path.startswith(("vera3/shared/", "vera3/services/")) and path.endswith(".py")
                 or path.startswith("vera3/infra/migrations/") for path in changed)
    chosen = sorted(tests) if server else ranked(changed, tests, timings)
    return [path.removeprefix("vera3/") for path in chosen]


# Explicit screen ownership. Shared CSS, shell/bootstrap and unknown backend
# dependencies retain the full gate. Do not infer coverage from a test name.
_SCREEN_TESTS = {
    "kanban.css": ("test_console_column_time_browser.py", "test_console_wait_columns_browser.py",
                   "test_console_drag_browser.py", "test_console_task_actions_browser.py"),
    "office-route.css": ("test_office_route_browser.py",),
    "virtual-office.css": ("test_virtual_office_browser.py", "test_virtual_office_people_browser.py"),
    "virtual-office-scene.css": ("test_virtual_office_browser.py", "test_virtual_office_people_browser.py"),
}
_STATIC = DASHBOARD + "src/dashboard/console/static/"
_SCREEN_PATHS = {
    **{"css/" + name: tests for name, tests in _SCREEN_TESTS.items()},
    "js/views/kanban.js": _SCREEN_TESTS["kanban.css"],
    "js/shell/office-route.js": _SCREEN_TESTS["office-route.css"],
    "js/shell/office-route-data.js": _SCREEN_TESTS["office-route.css"],
    **{"js/shell/" + name + ".js": _SCREEN_TESTS["virtual-office.css"] for name in (
        "virtual-office", "virtual-office-scene", "virtual-office-art", "virtual-office-path",
        "virtual-office-motion", "virtual-office-flight", "virtual-office-people",
        "virtual-office-model", "virtual-office-panel", "virtual-office-state", "virtual-office-stations",
        "virtual-office-flow", "virtual-office-details", "virtual-office-words", "virtual-office-cards",
        "virtual-office-links", "virtual-office-reads",
    )},
}


# Screen groups from the console's existing view module namespaces and tests.
# Select targeted test cases in the multi-screen fixture instead of re-running
# its unrelated screens. Unknown common modules (kit, api, main, shared CSS)
# deliberately have no group.
_GROUPS = (
    (("broker-", "broker.js"), ("broker.css", "broker-"),
     ("test_console_broker_*_browser.py", "test_console_opencode_browser.py"),
     ("test_broker_owner_usage", "test_broker_usage_and_queue", "test_broker_and_vera_data",
      "test_broker_admin", "test_empty_broker_sections")),
    (("finance-", "finance.js"), ("finance.css",),
     ("test_finance*_browser.py",), ()),
    (("agent-", "agents-", "agents.js", "studio-policies.js", "studio-source-matrix.js", "staff.js"),
     ("agent-", "agents-", "agents.css"),
     ("test_console_agent*_browser.py", "test_agent_usage_browser.py", "test_console_staff_roles_browser.py",
      "test_console_studio_policy_browser.py", "test_console_dispatcher_passport_browser.py",
      "test_console_developer_accounts_browser.py", "test_virtual_office_browser.py"),
     ("test_agent_form_keeps_active_state_when_the_model_catalog_fails",
      "test_agent_form_offers_only_models_the_account_lists_and_keeps_the_saved_one",
      "test_late_agent_save_does_not_close_the_new_task_draft",
      "test_executors_distinguish_two_sessions_and_responsibility",
      "test_office_people_structure_and_studio_templates", "test_activity_boundaries_and_hidden_studio",
      "test_directory_keeps_office_when_studio_is_down")),
    (("office-projects.js", "office-project-actions.js", "office-project-chats.js"),
     ("office-projects.css",),
     ("test_office_projects_browser.py", "test_office_project_transfer_browser.py",
      "test_console_project_filters_browser.py"), ("test_office_people_structure_and_studio_templates",)),
    (("office-journal.js", "journal-table.js", "department-journal.js"), ("journal.css",),
     ("test_console_office_journal_browser.py",), ("test_department_console_roundtrip",)),
    (("vera-wiki", "vera-people", "vera-map", "vera-person.js"), ("vera-map.css",),
     ("test_console_wiki_browser.py", "test_console_people_map_browser.py",
      "test_virtual_office_people_browser.py"), ("test_broker_and_vera_data",)),
)


def _screen_tests(path: str) -> tuple[str, ...] | None:
    relative = path.removeprefix(_STATIC)
    if relative in _SCREEN_PATHS:
        return _SCREEN_PATHS[relative]
    for scripts, styles, patterns, cases in _GROUPS:
        name = PurePosixPath(relative).name
        matches = ((relative.startswith("js/views/") and any(name.startswith(key) for key in scripts))
                   or (relative.startswith("css/") and any(name.startswith(key) for key in styles)))
        if not matches:
            continue
        unit = Path("vera3/tests/unit")
        files = []
        for pattern in patterns:
            found = sorted(file.name for file in unit.glob(pattern) if uses_chromium(file.read_bytes()))
            if not found:
                return None
            files.extend(found)
        return tuple(sorted(set(files))) + tuple(f"test_console_browser.py::{name}" for name in cases)
    return None


# Extra quick-only ownership proven by full-CI cross-screen regressions (#1161, #1180).
# Do not use these extra paths to certify a release as visual-only.
_AGENT_REFRESH = ("test_console_live_state_browser.py::test_background_agents_refresh_keeps_filters_and_scroll",)
_ACCESS_TOUCH = ("test_console_section_touch_browser.py::test_touch_controls_in_sections",)
_QUICK_EXTRA = {
    **{name: _AGENT_REFRESH for name in (
        "js/views/agent-directory.js", "css/agents-settings.css", "css/agents-screen.css",
    )},
    **{name: _ACCESS_TOUCH for name in (
        "js/views/agent-access.js", "js/views/agent-access-matrix.js", "js/views/agent-access-model.js",
        "js/views/studio-source-matrix.js", "css/agent-access.css",
    )},
    "js/views/agents-screen.js": _AGENT_REFRESH + _ACCESS_TOUCH,
    "js/views/inbox-item.js": ("test_inbox_browser.py", "test_inbox_problems_browser.py"),
    "js/views/kanban.js": ("test_console_browser.py::test_board_live_titles_age_and_reorder_keep_the_right_action",),
}


def _quick_owned(changed: list[str], tests: dict[str, str],
                 browser_files: set[str]) -> tuple[list[str], list[str]]:
    """Known screen owners are not ranked out; the old heuristic handles unknown paths."""
    selected: list[str] = []
    unmapped: list[str] = []
    functions: dict[str, set[str]] = {}
    for path in changed:
        if path.endswith(".md") or path in tests:
            continue  # Docs and explicitly changed test files need no ownership lookup.
        owned = ((_screen_tests(path) or ()) + _QUICK_EXTRA.get(path.removeprefix(_STATIC), ())
                 if path.startswith(_STATIC) else ())
        incomplete = not owned
        for name in owned:
            file, _, case = ("vera3/tests/unit/" + name).partition("::")
            if file not in browser_files:
                incomplete = True
                continue
            if case:
                if file not in functions:
                    try:
                        functions[file] = {node.name for node in ast.parse(tests[file]).body
                                           if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
                    except SyntaxError:
                        functions[file] = set()
                # A renamed or malformed test still runs its file rather than silently dropping it.
                if case in functions[file]:
                    selected.append(file + "::" + case)
                    continue
            selected.append(file)
        if incomplete:
            unmapped.append(path)
    return selected, unmapped


def _existing_asset(base: str, path: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{base}:{path}"], capture_output=True, check=False).returncode == 0


def release_browser_plan(base: str, head: str) -> dict:
    """Bounded screen selection; incomplete/unknown scope requires all browsers."""
    changed = _changed(base, head)
    selected = set()
    for path in changed:
        if path.endswith(".md"):
            continue
        if path.startswith(_STATIC):
            # New or renamed assets can have undiscovered consumers.
            if not Path(path).is_file() or not _existing_asset(base, path):
                return {"profile": "browser", "browser": []}
            owned = _screen_tests(path)
            if not owned:
                return {"profile": "browser", "browser": []}
            selected.update("tests/unit/" + name for name in owned)
        elif path.startswith("vera3/tests/unit/test_"):
            source = subprocess.run(["git", "show", f"{head}:{path}"], capture_output=True, check=False)
            if source.returncode:
                return {"profile": "browser", "browser": []}
            if uses_chromium(source.stdout):
                selected.add(path.removeprefix("vera3/"))
        else:
            # A mixed release with any unclassified runtime change cannot prove
            # these are the only affected screens.
            return {"profile": "browser", "browser": []}
    files = sorted(selected)
    if not files or not all(Path("vera3", name.split("::", 1)[0]).is_file() for name in files):
        return {"profile": "browser", "browser": []}
    digest = hashlib.sha256(json.dumps(files, separators=(",", ":")).encode()).hexdigest()
    visual = [p for p in changed if not p.endswith(".md")]
    return {"profile": "affected-" + digest, "browser": files,
            "visual_candidate": len(visual) == 1 and visual[0].removeprefix(_STATIC + "css/") in _SCREEN_TESTS}


if __name__ == "__main__":
    if sys.argv[1:2] == ["--quick"]:
        print(json.dumps(quick_tests(*sys.argv[2:])))
    elif sys.argv[1:2] == ["--release"]:
        print(json.dumps(release_browser_plan(*sys.argv[2:])))
    else:
        print("true" if needs_browser(*sys.argv[1:]) else "false")
