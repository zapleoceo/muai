"""Report whether a Git diff changes the console interface or its browser tests."""
from __future__ import annotations

import ast
import copy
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


def quick_tests(base: str, head: str) -> dict[str, list[str]]:
    """Select related unit tests and browser tests for one quick job."""
    from affected_tests import BROWSER, ranked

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
    related = [path for path in browser_matches if path not in changed]
    browser = explicit + related[:max(0, 2 - len(explicit))]
    return {
        "unit": [path.removeprefix("vera3/") for path in matches if path not in browser_files][:24],
        "browser": [path.removeprefix("vera3/") for path in browser]
        or [SMOKE_FALLBACK.removeprefix("vera3/")],
    }


if __name__ == "__main__":
    if sys.argv[1:2] == ["--quick"]:
        print(json.dumps(quick_tests(*sys.argv[2:])))
    else:
        print("true" if needs_browser(*sys.argv[1:]) else "false")
