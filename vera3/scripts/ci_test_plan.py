"""Select the tests for the exact diff that GitHub checks out."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tokenize
from io import StringIO
from pathlib import Path
from typing import Any

from affected_tests import BROWSER, ranked

UNIT = Path("vera3/tests/unit")
UI = re.compile(r"^vera3/services/[^/]+/(?:.*/)?(?:static|templates)/")
DASHBOARD_UI = frozenset({
    "assets_routes.py", "auth_routes.py", "gmail_oauth.py", "render.py", "slack_connect.py",
    "telegram_login.py", "console/auth_routes.py", "console/headers.py", "console/legacy_pages.py",
    "console/login.py", "console/pages.py", "console/prefs.py",
})
SMOKE = str(UNIT / "test_console_browser.py").replace("\\", "/")


def browser_test(path: str, text: str) -> bool:
    if path.endswith("_browser.py") or BROWSER.search(text):
        return True
    return "chromium" in text and any(
        token.type == tokenize.NAME and token.string == "chromium"
        for token in tokenize.generate_tokens(StringIO(text).readline)
    )


def interface_change(path: str) -> bool:
    return bool(UI.search(path)) or (
        path.startswith("vera3/services/dashboard/src/dashboard/")
        and path.removeprefix("vera3/services/dashboard/src/dashboard/") in DASHBOARD_UI
    )


def limited(order: list[str], changed: set[str], limit: int) -> list[str]:
    direct = [path for path in order if path in changed]
    related = [path for path in order if path not in changed]
    return direct + related[:max(0, limit - len(direct))]


def plan(changed: list[str], tests: dict[str, str], timings: dict[str, float], *, full: bool) -> dict[str, Any]:
    browser_files = {path for path, text in tests.items() if browser_test(path, text)}
    changed_set = set(changed)
    browser = any(interface_change(path) or path in browser_files or path.endswith("_browser.py")
                  for path in changed)
    order = [] if full else ranked(changed, tests, timings)
    unit = limited([path for path in order if path not in browser_files], changed_set, 24)
    chromium: list[str] = []
    if browser:
        chromium = sorted(browser_files) if full else limited(
            [path for path in order if path in browser_files], changed_set, 8,
        )
    if browser and not full and not chromium and SMOKE in tests:
        chromium = [SMOKE]
    return {
        "full": full,
        "browser": browser,
        "collect": ["test", "e2e-packages"] if browser else ["test"],
        "browser_shards": [1, 2, 3, 4, 5] if full else [1],
        "unit_tests": [path.removeprefix("vera3/") for path in unit],
        "browser_tests": [path.removeprefix("vera3/") for path in chromium],
    }


def main() -> None:
    base, head, event, branch = sys.argv[1:]
    changed = subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z", base, head],
                                       encoding="utf-8").split("\0")[:-1]
    full = event == "pull_request" and branch.startswith("release/")
    tests = {path.as_posix(): path.read_text(encoding="utf-8") for path in UNIT.glob("test_*.py")}
    timings = json.loads(Path("vera3/tests/ci_shard_timings.json").read_text(encoding="utf-8"))
    print(json.dumps(plan(changed, tests, timings, full=full), separators=(",", ":")))


if __name__ == "__main__":
    main()
