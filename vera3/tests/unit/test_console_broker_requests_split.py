"""Разделение экрана «Запросы» Брокера (Пульт, этап 8): внешние функции прежние, модули не длиннее
200 строк, круговых импортов нет, таймер один и останавливается при закрытии."""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import test_console_browser as shared
from dashboard.console.pages import STATIC_DIR

served = shared.served
chromium = shared.chromium

VIEWS = Path(STATIC_DIR) / "js" / "views"
#: модуль → его экспорт; у прежнего `broker-requests.js` наружу только `brokerRequests`
EXPORTS = {
    "broker-requests.js": ["brokerRequests"],
    "broker-requests-words.js": ["columns", "cost", "duration", "modes", "periods", "requestMode", "shown",
                                 "states"],
    "broker-requests-filters.js": ["requestControls"],
    "broker-requests-details.js": ["detailsView", "requestDrawer"],
    "broker-requests-reads.js": ["interval", "requestReads", "zone"],
}
_IMPORT = re.compile(r"""^import\b[^"']*["'](\.{1,2}/[^"']+)["']""", re.MULTILINE)
#: Каждая видимая колонка имеет отдельное меню; фильтры не вынесены над таблицей.
FIELDS = [["range", "from", "to"], ["request_id", "label"], ["project_name", "workflow", "capability"],
          ["request_kind"], ["status"], ["provider_name"], ["model_name"], ["latency_min", "latency_max"],
          ["tokens_min", "tokens_max"], ["cost_min", "cost_max"]]
HEADERS = ["Время", "ID запроса", "Проект", "Режим запуска", "Статус", "Провайдер", "Модель",
           "Время ответа", "Токены", "Стоимость"]
ROW = {"ref": "job-4", "request_id": "job-4", "state": "running", "project": "vera",
       "provider": "codex-sub", "model": "test-model", "kind": "job",
       "created_at": "2026-12-10T10:00:00", "cost_usd": 0}


def _source(name: str) -> str:
    return (VIEWS / name).read_text(encoding="utf-8")


def test_every_part_is_at_most_200_lines() -> None:
    for name in EXPORTS:
        assert len(_source(name).splitlines()) <= 200, name


def test_parts_import_each_other_without_cycles() -> None:
    graph = {name: [Path(link).name for link in _IMPORT.findall(_source(name))
                    if Path(link).name in EXPORTS] for name in EXPORTS}
    done: set[str] = set()

    def visit(name: str, path: tuple[str, ...]) -> None:
        assert name not in path, " → ".join((*path, name))
        if name in done:
            return
        for target in graph[name]:
            visit(target, (*path, name))
        done.add(name)

    for name in graph:
        visit(name, ())
    assert all("broker-requests.js" not in targets for targets in graph.values())  # экран никто из частей не зовёт


def test_the_section_still_loads_the_same_module_by_the_same_name() -> None:
    apps = (Path(STATIC_DIR) / "js" / "apps.js").read_text(encoding="utf-8")
    assert 'lazy("./views/broker-requests.js", "brokerRequests", "broker-requests")' in apps


def test_one_place_for_state_one_reader_listeners_once() -> None:
    sources = {name: _source(name) for name in EXPORTS}
    for name, text in sources.items():
        assert not re.search(r"^(?:let|var)\s", text, re.MULTILINE), name  # состояния уровня модуля нет
    assert sum(text.count("setInterval(") for text in sources.values()) == 0
    assert sum(text.count("readShown(") for text in sources.values()) == 1
    assert sum(text.count("new ResizeObserver(") for text in sources.values()) == 1
    listeners = {name: text.count("addEventListener(") for name, text in sources.items()}
    assert listeners == {**dict.fromkeys(EXPORTS, 0), "broker-requests.js": 3}
    assert "const s = {" in sources["broker-requests.js"]
    assert all("const s = {" not in text for name, text in sources.items() if name != "broker-requests.js")


@pytest.mark.asyncio
async def test_exports_and_reads_stop_in_the_browser(served, chromium, sqlite_db):
    page, errors = await shared.open_console(chromium, served, 1280, "#summary")
    reads = {"requests": 0}

    async def data(route):
        path = urlsplit(route.request.url).path.removeprefix("/console/api/studio/broker/")
        if path == "requests":
            reads["requests"] += 1
            await route.fulfill(json={"items": [ROW], "next_page": None})
        elif path == "requests/queue":
            await route.fulfill(json={"by_status": {"pending": 0, "running": 1}})
        else:
            await route.fallback()

    async def quiet() -> None:
        await asyncio.sleep(0.4)

    await page.clock.install()
    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    await page.locator("#dock button").first.wait_for()
    names = await page.evaluate("""async names => {
      const found = {};
      for (const name of names) found[name] = Object.keys(await import('./static/js/views/' + name)).sort();
      return found;
    }""", list(EXPORTS))
    assert names == EXPORTS

    start = """async () => {
      const {brokerRequests} = await import('./static/js/views/broker-requests.js');
      const root = document.createElement('div');
      document.body.append(root);
      const view = brokerRequests(root, {});
      window.__breq = {view, root};
      return Object.keys(view).sort();
    }"""

    async with shared.answers(page, ["studio/broker/requests"]):
        keys = await page.evaluate(start)
    assert keys == ["aim", "dispose", "refresh"]
    assert await page.locator(".breq-form").count() == 0
    headers = await page.evaluate(
        "() => [...window.__breq.root.querySelectorAll('.breq-table thead button')].map(e => e.getAttribute('aria-label'))")
    assert headers == HEADERS
    for index, name in enumerate(HEADERS):
        await page.evaluate("i => window.__breq.root.querySelectorAll('.breq-table thead button')[i].click()", index)
        menu = page.get_by_role("dialog", name=name, exact=True)
        fields = await menu.locator(".breq-column-form [name]").evaluate_all("es => es.map(e => e.name)")
        assert fields == FIELDS[index]
        assert await menu.get_by_role("button", name="По возрастанию ↑").count() == 1
        assert await menu.get_by_role("button", name="По убыванию ↓").count() == 1
        await menu.get_by_role("button", name="Закрыть", exact=True).click()

    # Список читается сам, пока экран виден.
    before = reads["requests"]
    async with shared.answers(page, ["studio/broker/requests"]):
        await page.clock.fast_forward(5_000)
    assert reads["requests"] == before + 1

    # После dispose() ни одного чтения.
    await page.evaluate("() => window.__breq.view.dispose()")
    total = reads["requests"]
    for _ in range(4):
        await page.clock.fast_forward(5_000)
    await quiet()
    assert reads["requests"] == total

    # Экран убран со страницы без dispose(): он больше не виден и не читает.
    async with shared.answers(page, ["studio/broker/requests"]):
        await page.evaluate(start)
    await page.evaluate("() => window.__breq.root.remove()")
    await quiet()
    total = reads["requests"]
    await page.clock.fast_forward(5_000)
    for _ in range(4):
        await page.clock.fast_forward(5_000)
    await quiet()
    assert reads["requests"] == total
    assert not errors
    await page.context.close()
