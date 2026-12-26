"""Report whether a Git diff changes the console interface or its browser tests."""
from __future__ import annotations

import re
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
BROWSER_FIXTURE = re.compile(rb"\bchromium\b")


def is_interface(path: str) -> bool:
    """Static assets, HTML entry points and contracts directly used by the console."""
    return path.startswith(UI_ROOTS) or path in UI_FILES or (
        path.startswith(CONSOLE) and path.endswith(("_view.py", "_contracts.py")))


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
        for revision in (head, base):
            source = subprocess.run(["git", "show", f"{revision}:{path}"], capture_output=True, check=False)
            if source.returncode == 0 and BROWSER_FIXTURE.search(source.stdout):
                return True
    return False


if __name__ == "__main__":
    print("true" if needs_browser(*sys.argv[1:]) else "false")
