"""Report whether a Git diff changes the console interface or its browser tests."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import PurePosixPath

DASHBOARD = "vera3/services/dashboard/src/dashboard/"
CONSOLE = DASHBOARD + "console/"
UI_ROOTS = (CONSOLE + "static/", CONSOLE + "templates/", DASHBOARD + "ui/")
UI_FILES = {CONSOLE + path for path in (
    "pages.py", "routes.py", "contracts.py", "queue_view.py", "queue_changes.py", "queue_search.py",
    "live.py", "live_repo.py", "session.py", "headers.py", "mount.py", "auth_routes.py", "login.py", "prefs.py",
)} | {DASHBOARD + path for path in ("render.py", "assets_routes.py", "auth_routes.py")} | {
    "vera3/tests/unit/console_kit.py",
}


def is_interface(path: str) -> bool:
    """Static assets, HTML entry points and contracts directly used by the console."""
    return path.startswith(UI_ROOTS) or path in UI_FILES or (
        path.startswith(CONSOLE) and path.endswith(("_view.py", "_contracts.py")))


def uses_chromium(source: bytes) -> bool:
    """A fixture reference counts; documentation and synthetic test strings do not."""
    try:
        nodes = ast.walk(ast.parse(source))
    except SyntaxError:
        return b"chromium" in source
    return any((isinstance(node, ast.arg) and node.arg == "chromium")
               or (isinstance(node, ast.Name) and node.id == "chromium")
               or (isinstance(node, ast.Attribute) and node.attr == "chromium") for node in nodes)


def needs_browser(base: str, head: str) -> bool:
    """Use both revisions so renaming or deleting a browser test still runs its suite."""
    diff = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"])
    for raw in diff.split(b"\0"):
        path = raw.decode("utf-8", errors="surrogateescape")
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


if __name__ == "__main__":
    print("true" if needs_browser(*sys.argv[1:]) else "false")
