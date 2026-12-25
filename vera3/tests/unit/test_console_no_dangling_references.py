"""Ничто в пульте не ссылается на удалённые файлы, адреса и модули."""
from __future__ import annotations

import ast
import re
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[2] / "services" / "dashboard" / "src" / "dashboard"
STATIC = DASHBOARD / "console" / "static"
STATIC_URL = "/console/static/"

# Удалённые адреса. Любая строка пульта, начинающаяся с них, ведёт в 404 или закладку.
REMOVED_URLS = (
    "/approvals", "/api/approvals", "/graph", "/api/graph", "/events", "/search-ui", "/_progress",
    "/control/", "/hub/upstream", "/hub/agent", "/office/hourly/mobile", "/entities/duplicates",
    "/entities/merge", "/entities/queue", "/entities/suggestion", "/entities/analyze",
    "/tasks/", "/ui/chat", "/journal", "/api/journal",
)
_QUOTED_PATH = re.compile(r"""["'`](/[A-Za-z0-9_./{}$-]*)""")
_IMPORT = re.compile(r"""(?:import|from)\s*(?:[^'"()]*?\s)?\(?\s*["'](\.{1,2}/[^"']+)["']|import\(\s*["'](\.{1,2}/[^"']+)["']""")
_HTML_REF = re.compile(r"""(?:src|href)=["']([^"'#?]+)""")
_CSS_URL = re.compile(r"""url\(["']?([^"')?#]+)""")


def _static_files() -> list[Path]:
    return [p for p in STATIC.rglob("*") if p.suffix in {".js", ".css", ".html"}]


def _resolve(owner: Path, ref: str) -> Path | None:
    if ref.startswith(("http:", "https:", "data:", "//", "mailto:")):
        return None
    if ref.startswith(STATIC_URL):
        return STATIC / ref[len(STATIC_URL):]
    if ref.startswith(("/", "../")):
        return None
    if owner.suffix == ".html":  # страницы отдаются как /console/, адреса от корня пульта
        return STATIC.parent / ref.removeprefix("__ROOT__")
    return (owner.parent / ref).resolve()


def test_static_tree_has_files_to_check():
    assert len(_static_files()) > 30


def test_every_static_reference_points_at_an_existing_file():
    missing = []
    for path in _static_files():
        text = path.read_text(encoding="utf-8")
        refs = [m[0] or m[1] for m in _IMPORT.findall(text)] if path.suffix == ".js" else []
        if path.suffix == ".html":
            refs += _HTML_REF.findall(text)
        if path.suffix == ".css":
            refs += _CSS_URL.findall(text)
        for ref in refs:
            if not Path(ref).suffix:  # «login» — адрес страницы, не файл
                continue
            target = _resolve(path, ref)
            if target is not None and not target.exists():
                missing.append(f"{path.relative_to(STATIC)} -> {ref}")
    assert not missing, missing


def test_console_pages_do_not_link_to_removed_addresses():
    found = []
    for path in _static_files():
        for ref in _QUOTED_PATH.findall(path.read_text(encoding="utf-8")):
            if ref.startswith("/console"):
                continue
            if any(ref == url.rstrip("/") or ref.startswith(url) for url in REMOVED_URLS):
                found.append(f"{path.relative_to(STATIC)}: {ref}")
    assert not found, found


def test_python_files_name_no_missing_static_file():
    missing = []
    for path in (DASHBOARD / "console").rglob("*.py"):
        for ref in re.findall(r"""["']/console/static/([^"'?#]+\.[a-z]+)""", path.read_text(encoding="utf-8")):
            if not (STATIC / ref).exists():
                missing.append(f"{path.name} -> {ref}")
    assert not missing, missing


def test_every_dashboard_import_resolves_to_a_module():
    """Нет импорта удалённого модуля `dashboard.*` ни в коде, ни в точках подключения."""
    missing = []
    for path in DASHBOARD.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "dashboard":
                names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names if a.name.split(".")[0] == "dashboard"]
            for name in names:
                parts = name.split(".")[1:]
                base = DASHBOARD.joinpath(*parts)
                if parts and not (base.with_suffix(".py").exists() or (base / "__init__.py").exists()
                                  or DASHBOARD.joinpath(*parts[:-1]).with_suffix(".py").exists()):
                    missing.append(f"{path.relative_to(DASHBOARD)}: {name}")
    assert not missing, missing


def test_app_mounts_only_existing_routers():
    import dashboard.app as app_module

    paths = {getattr(route, "path", "") for route in app_module.app.routes}
    assert "/console/static" in paths or any(p.startswith("/console") for p in paths)


#: Файлы `static/studio/*` до слияния U1. Вкладки, открытые до переезда, зовут их по старым адресам.
LEGACY_STUDIO_FILES = (
    "activity.js", "agent-data.js", "agent-fields.js", "agents.js", "apps.css", "broker-usage.js",
    "broker.css", "broker.js", "center.css", "center.js", "context.js", "department-journal.js",
    "department-library.js", "department.css", "department.js", "desk.css", "dusk.webp",
    "event-names.js", "flows.js", "hub-status.js", "mark.svg", "office.js", "owner-usage.js",
    "roles.js", "roster.js", "staff.js", "team-map.js", "ui.js", "vera.js", "workspace.css",
)


def test_old_studio_addresses_still_land_on_existing_files():
    from dashboard.console.mount import moved_studio_file

    missing = []
    for name in LEGACY_STUDIO_FILES:
        location = moved_studio_file(name).headers["location"]
        assert location.startswith(STATIC_URL), name
        if not (STATIC / location[len(STATIC_URL):]).is_file():
            missing.append(f"{name} -> {location}")
    assert not missing, missing


def test_static_tree_no_longer_refers_to_the_old_studio_folder():
    """Живые файлы пульта грузят модули по новым путям: `static/studio/` осталась только как алиас."""
    assert not (STATIC / "studio").exists()
    found = []
    for path in _static_files():
        text = path.read_text(encoding="utf-8")
        if re.search(r"""["'`(/](?:\.\./)?(?:static/)?studio/[\w.-]+\.(?:js|css|webp|svg)""", text):
            found.append(str(path.relative_to(STATIC)))
    assert not found, found
