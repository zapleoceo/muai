"""Report whether a Git diff changes the console interface or its browser tests."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path, PurePosixPath

DASHBOARD = "vera3/services/dashboard/src/dashboard/"
CONSOLE = DASHBOARD + "console/"
UI_ROOTS = (CONSOLE + "static/", CONSOLE + "templates/", DASHBOARD + "ui/")
UI_FILES = {CONSOLE + path for path in (
    "pages.py", "routes.py", "contracts.py", "queue_view.py", "queue_changes.py", "queue_search.py",
    "live.py", "live_repo.py", "session.py", "headers.py", "mount.py", "auth_routes.py", "login.py", "prefs.py",
    "legacy_pages.py", "direct_login.py", "library.py", "sso_repo.py",
)} | {DASHBOARD + path for path in (
    "render.py", "assets_routes.py", "auth_routes.py", "gmail_oauth.py", "slack_connect.py", "telegram_login.py",
    "app.py", "auth.py", "csrf.py",
)} | {
    "vera3/shared/vera_shared/timeutil.py",
    "vera3/tests/unit/console_kit.py",
}
SMOKE_FALLBACK = "vera3/tests/unit/test_console_gestures.py"


def is_interface(path: str) -> bool:
    """Static assets, HTML entry points and contracts directly used by the console."""
    return path.startswith(UI_ROOTS) or path in UI_FILES or (
        path.startswith(CONSOLE) and path.endswith(("_view.py", "_contracts.py")))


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
    for path in _changed(base, head):
        if is_interface(path):
            return True
        name = PurePosixPath(path)
        if name.parent.as_posix() != "vera3/tests/unit" or not name.match("test_*.py"):
            continue
        if name.name.endswith("_browser.py"):
            return True
        for revision in (head, base):
            source = subprocess.run(["git", "show", f"{revision}:{path}"], capture_output=True, check=False)
            if source.returncode == 0 and uses_chromium(source.stdout):
                return True
    return False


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
