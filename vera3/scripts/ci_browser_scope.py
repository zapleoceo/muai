"""Report whether a Git diff changes the console interface or its browser tests."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath

DASHBOARD = "vera3/services/dashboard/"
FINANCIER = Path(DASHBOARD, "src/dashboard/console/financier")
FINANCE_RESUME = (FINANCIER / "resume.py").as_posix()
FINANCE_RESUME_WORKERS = {FINANCIER / f"{name}.py" for name in (
    "agent", "backlog", "engine_role", "event_review", "gate", "passes", "review", "service",
)}
# The background module registers scheduled callbacks even when imported by the web app.
WORKER_CALLERS = {
    "dashboard.console.prompt_review": "dashboard/console/prompt_nightly.py",
    "dashboard.console.prompt_nightly": "dashboard/background.py",
}
WORKER_IMPORTER = "dashboard/console/prompt_review.py"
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
    """Resume handles broker receipts in the worker; a new consumer needs review."""
    from affected_tests import references

    for file in Path(DASHBOARD, "src").rglob("*.py"):
        if file in FINANCE_RESUME_WORKERS:
            continue
        source = file.read_text(encoding="utf-8")
        if "resume" not in source:
            continue
        if any(ref.endswith(".financier.resume") or
               (file.is_relative_to(FINANCIER) and ref.startswith(".") and ref.endswith(".resume"))
               for ref in references(source)):
            return True
    return False


def changes_dashboard_import(paths: list[str]) -> bool:
    """Identify changed shared modules that dashboard code imports."""
    from affected_tests import module_name, references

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


def needs_browser(base: str, head: str) -> bool:
    """Use both revisions so renaming or deleting a browser test still runs its suite."""
    changed = _changed(base, head)
    for path in changed:
        if is_interface(path) and (path != FINANCE_RESUME or finance_resume_reaches_interface()):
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
    return changes_dashboard_import(changed)


def quick_tests(base: str, head: str) -> dict[str, list[str]]:
    """Select related unit tests and, for interface changes, one small browser job."""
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
    return {
        "unit": [path.removeprefix("vera3/") for path in matches if path not in browser_files][:24],
        "browser": [path.removeprefix("vera3/") for path in matches if path in browser_files][:2]
        or [SMOKE_FALLBACK.removeprefix("vera3/")],
    }


if __name__ == "__main__":
    if sys.argv[1:2] == ["--quick"]:
        print(json.dumps(quick_tests(*sys.argv[2:])))
    else:
        print("true" if needs_browser(*sys.argv[1:]) else "false")
