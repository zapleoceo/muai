"""Which Chromium test files a changed console asset needs in the pull request check.

The owner of a screen is read from the console itself: `js/apps.js` says which section loads which view
module, and the import graph says which views a module reaches. Code reached from the shell is shared by
every screen. The full set still runs on master after the merge."""
from __future__ import annotations

import posixpath
import re
import subprocess
from collections import defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path

_IMPORT = re.compile(r"""(?:\bfrom\s+|\bimport\s*\(\s*|\bimport\s+)["'](\.[^"']+)["']""")
_VIEW = re.compile(r'const (\w+) = (?:lazy|drawn)\(\(\) => import\("\./(views/[\w-]+\.js)"\), "\w+"'
                   r'(?:, (\[[^\]]*\]|"[\w-]+"))?\)')
_OWN_SECTION = re.compile(r'\["([\w-]+)", "[^"]*", "[\w-]+", (\w+)\]')
_PLAIN_SECTION = re.compile(r'\["([\w-]+)", "[^"]*", "[\w-]+"\]')
_APP = re.compile(r"\n  (\w+): \{\n(.*?)\n  \},", re.S)
# The task and message cards open over any screen, but their tests address them directly.
_CARDS = {"js/views/task.js": "task", "js/views/inbox-message.js": "event"}
_API = "js/api.js"


class Console:
    """Sections that show each module and style, read from the console sources."""

    def __init__(self, static: Path) -> None:
        sources = {path.relative_to(static).as_posix(): path.read_text(encoding="utf-8")
                   for path in static.rglob("*.js")}
        self.users: dict[str, set[str]] = defaultdict(set)
        for name, source in sources.items():
            for target in _IMPORT.findall(source):
                self.users[posixpath.normpath(posixpath.join(posixpath.dirname(name), target))].add(name)
        apps = sources.get("js/apps.js", "")
        owned: dict[str, set[str]] = defaultdict(set)
        for key, variable in _OWN_SECTION.findall(apps):
            owned[variable].add(key)
        for app, body in _APP.findall(apps):
            drawn = re.search(r"render: (\w+)", body)
            if drawn:
                owned[drawn[1]] |= {app, *_PLAIN_SECTION.findall(body)}
        legacy = apps.partition("const legacyTeam")[2].partition(";")[0]
        owned["teamView"] |= set(re.findall(r'\["([\w-]+)", "', legacy))
        self.views: dict[str, set[str]] = {}
        self.styles: dict[str, set[str]] = defaultdict(set)
        for variable, module, styles in _VIEW.findall(apps):
            self.views["js/" + module] = owned[variable]
            for style in re.findall(r"[\w-]+", styles):
                self.styles[f"css/{style}.css"] |= owned[variable]
        index = static / "index.html"
        page = index.read_text(encoding="utf-8") if index.is_file() else ""
        self.shared_styles = set(re.findall(r"css/[\w-]+\.css", page))

    def sections(self, asset: str) -> set[str] | None:
        """None means every screen, or an asset nothing here can place."""
        if asset.endswith(".css"):
            return None if asset in self.shared_styles else self.styles.get(asset) or None
        seen: set[str] = set()
        queue, found = [asset], set()
        while queue:
            module = queue.pop()
            if module in seen:
                continue
            seen.add(module)
            if module in _CARDS:
                found.add(_CARDS[module])
                continue
            if module in self.views:
                found |= self.views[module]
                continue
            for user in self.users.get(module, ()):
                if user == "js/main.js" or (user.startswith("js/shell/") and not module.startswith("js/shell/")):
                    return None
                if user != "js/apps.js":
                    queue.append(user)
        return found or None


def _only_adds_lines(base: str, head: str, path: str) -> bool:
    diff = subprocess.check_output(["git", "diff", "--unified=0", base, head, "--", path]).decode("utf-8", "replace")
    return not any(line.startswith("-") and not line.startswith("---") for line in diff.splitlines())


def screen_tests(base: str, head: str, assets: Iterable[str], static: str, tests: dict[str, str],
                 explicit: Callable[[str], tuple[str, ...] | None]) -> list[str] | None:
    """Test files (or `file::case`) for the changed assets; None asks for the whole browser set."""
    changed = [path for path in assets if path.startswith(static) and not path.endswith(".md")]
    if not changed:
        return []
    console = Console(Path(static))
    selected: set[str] = set()
    additions = False
    for path in changed:
        asset = path.removeprefix(static)
        # A new request in api.js belongs to the screen that calls it, which changes in the same diff.
        if asset == _API and _only_adds_lines(base, head, path):
            additions = True
            continue
        owned = explicit(path)
        if owned:
            selected.update("vera3/tests/unit/" + name for name in owned)
            continue
        sections = console.sections(asset)
        if not sections:
            return None
        address = re.compile(r"""(?:#|hash=['"])(?:%s)(?![\w-])""" % "|".join(map(re.escape, sorted(sections))))
        found = [name for name, source in tests.items() if address.search(source)]
        if not found:
            return None
        selected.update(found)
    return None if additions and not selected else sorted(selected)
