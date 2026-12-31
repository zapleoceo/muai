"""Виртуальный офис разделён на части: внешние функции прежние, состояние в одном модуле, своих таймеров у сцены нет."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console import pages, session

served = browser.served
chromium = browser.chromium
SHELL = pages.STATIC_DIR / "js" / "shell"
PARTS = ("virtual-office.js", "virtual-office-state.js", "virtual-office-stations.js", "virtual-office-panel.js",
         "virtual-office-motion.js", "virtual-office-reads.js")
_LOCAL = re.compile(r"""^import\s[^;]*?from\s+["']\./([^"']+)["']""", re.MULTILINE)
_EXPORT = re.compile(r"""^export\s+(?:async\s+)?(?:function|const)\s+(\w+)""", re.MULTILINE)


def _text(name: str) -> str:
    return (SHELL / name).read_text(encoding="utf-8")


def test_each_part_is_short_and_says_what_it_does():
    for name in PARTS:
        lines = _text(name).splitlines()
        assert 0 < len(lines) <= 200, name
        assert lines[0].startswith("/** "), name


def test_office_modules_import_no_circle():
    graph = {path.name: _LOCAL.findall(path.read_text(encoding="utf-8")) for path in SHELL.glob("virtual-office*.js")}
    assert set(PARTS) <= set(graph)

    def walk(name: str, trail: tuple[str, ...]) -> None:
        assert name not in trail, " -> ".join((*trail, name))
        for child in graph.get(name, []):
            walk(child, (*trail, name))

    for name in graph:
        walk(name, ())


def test_the_entry_point_is_the_same_single_function():
    assert _EXPORT.findall(_text("virtual-office.js")) == ["virtualOffice"]
    assert 'import { virtualOffice } from "./virtual-office.js";' in _text("desktop.js")
    # Части зовёт только сама сцена: переходников и других входов нет.
    for name in PARTS[1:]:
        users = [p.name for p in pages.STATIC_DIR.rglob("*.js") if f"./{name}" in p.read_text(encoding="utf-8")]
        assert set(users) <= set(PARTS), (name, users)


def test_mutable_state_is_declared_in_one_module():
    """Сцена и её части своих `let` не держат: всё изменяемое — поля объекта из `officeState`."""
    lets = {name: re.findall(r"\blet\s+(\w+)", _text(name)) for name in PARTS}
    # Единственный `let` — срок одного запроса внутри `withDeadline`, он живёт один вызов.
    assert lets == {name: (["timer"] if name == "virtual-office-reads.js" else []) for name in PARTS}
    state = _text("virtual-office-state.js")
    for field in ("selected", "people", "data", "settled", "first", "opened", "visible"):
        assert re.search(rf"\b{field}:", state), field
    assert "officeState()" in _text("virtual-office.js")


@pytest.mark.asyncio
async def test_parts_load_with_the_desktop_and_its_build_version():
    started = set(pages.start_modules())
    paths = {f"js/shell/{name}" for name in PARTS}
    assert paths.isdisjoint(started)
    assert pages._fingerprint() == pages.STATIC_VERSION
    async with client(console_app(), signed_in=False) as console:
        for path in paths:
            response = await console.get(f"/console/static/{pages.STATIC_VERSION}/{path}")
            assert response.status_code == 200 and response.headers["cache-control"].endswith("immutable")


def test_document_names_every_part():
    text = (pages.STATIC_DIR.parents[5] / "docs" / "console-virtual-office.md").read_text(encoding="utf-8")
    for name in PARTS[1:]:
        assert f"-{name.removeprefix('virtual-office-')}" in text, name


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1280])
async def test_office_keeps_its_face_and_has_no_timer_of_its_own(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 840})
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": browser.console_token(), "url": served}])
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        await page.goto(f"{served}/console/", wait_until="domcontentloaded")
        found = await page.evaluate("""async url => {
          const module = await import(url);
          const set = window.setInterval, timers = [];
          window.setInterval = (...args) => { timers.push(args[1]); return set(...args); };
          let office;
          try {
            office = module.virtualOffice({task() {}, open() {}});
            document.body.append(office.root);
            await office.first;
          } finally { window.setInterval = set; }
          const controls = [...office.root.querySelectorAll('[data-vo-control]')].map(b => b.textContent);
          office.root.remove();
          return {exports: Object.keys(module), returned: Object.keys(office), timers, controls};
        }""", f"./static/{pages.STATIC_VERSION}/js/shell/virtual-office.js")
        # Чтение по видимости и его остановку проверяет test_console_visible_reads_browser.py.
        assert found == {"exports": ["virtualOffice"], "returned": ["root", "first", "renamed"], "timers": [],
                         "controls": ["События", "Демо", "Обновить", "Свернуть", "Закрыть"]}
        assert not errors
    finally:
        await page.context.close()
