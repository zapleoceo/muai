"""Экран карточки задачи разделён на модули: внешние функции прежние, переходников и кругов нет, части малы."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import pages, session

served = browser.served
chromium = browser.chromium
VIEWS = pages.STATIC_DIR / "js" / "views"
#: Что каждый модуль отдаёт наружу. До разделения `task.js` отдавал только `taskView`.
EXPORTS = {
    "task.js": ["taskView"],
    "task-actions.js": ["actions"],
    "task-brief.js": ["nextStep"],
    "task-comments.js": ["comments"],
    "task-details.js": ["taskDetails"],
    "task-handoff.js": ["effort", "handoff"],
    "task-link-form.js": ["linkForm", "unlink"],
    "task-linked.js": ["linkedCards", "linkedList"],
    "task-menu.js": ["closeMenuOutside", "menu"],
    "task-note.js": ["noteForm"],
    "task-order.js": ["assignment"],
    "task-question.js": ["ANSWERABLE", "otherwise", "question"],
    "task-reread.js": ["newest", "reread", "sentAndReread"],
    "task-story.js": ["story"],
    "task-summary.js": ["fold", "label", "portrait", "stateLine", "taskSummary", "worked"],
}
_EXPORT = re.compile(r"^export (?:async )?(?:function|const|let|class) (\w+)", re.MULTILINE)
_DEFINED = re.compile(r"^(?:export )?(?:async )?(?:function|const|let|class) (\w+)", re.MULTILINE)
_IMPORT = re.compile(r"""^import [^"']*["'](\.{1,2}/[^"']+)["']""", re.MULTILINE)
HEIGHT = {390: 844, 1280: 800}


def _text(name: str) -> str:
    return (VIEWS / name).read_text(encoding="utf-8")


def test_parts_are_small_and_export_the_same_surface():
    defined: dict[str, str] = {}
    for name, names in EXPORTS.items():
        text = _text(name)
        assert len(text.splitlines()) <= 200, name
        assert sorted(_EXPORT.findall(text)) == names, name
        # переходников нет: модуль ничего не пересылает из другого
        assert not re.search(r"^export\s*(?:\*|\{)", text, re.MULTILINE), name
        for item in _DEFINED.findall(text):
            assert item not in defined, f"{item}: {defined.get(item)} и {name}"
            defined[item] = name


def test_mutable_state_lives_in_one_module():
    maps = {name: _text(name).count("new Map(") for name in EXPORTS}
    assert {name: n for name, n in maps.items() if n} == {"task-reread.js": 1, "task-actions.js": 1, "task-details.js": 1, "task-linked.js": 1}
    assert re.search(r"^export const newest = new Map\(\);$", _text("task-reread.js"), re.MULTILINE)
    assert re.search(r"^const recent = new Map\(\);$", _text("task-actions.js"), re.MULTILINE)


def test_no_import_cycles_and_only_main_opens_the_screen():
    graph = {name: {Path(ref).name for ref in _IMPORT.findall(_text(name)) if ref.startswith("./")} & set(EXPORTS)
             for name in EXPORTS}
    done: set[str] = set()

    def visit(name: str, path: tuple[str, ...]) -> None:
        assert name not in path, " -> ".join((*path, name))
        if name not in done:
            for nxt in graph[name]:
                visit(nxt, (*path, name))
            done.add(name)

    for name in EXPORTS:
        visit(name, ())
    callers = [p.relative_to(pages.STATIC_DIR).as_posix() for p in (pages.STATIC_DIR / "js").rglob("*.js")
               if re.search(r"""["']\.{1,2}/(?:views/)?task\.js["']""", p.read_text(encoding="utf-8"))]
    assert callers == ["js/main.js"]


def test_new_parts_are_preloaded_with_this_build():
    modules = pages.start_modules()
    assert {f"js/views/{name}" for name in EXPORTS} <= set(modules)
    assert re.fullmatch(r"[0-9a-f]{12}", pages.STATIC_VERSION)


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [390, 1280])
async def test_card_uses_the_same_modules_and_shows_every_part(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": HEIGHT[width]}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    problems = browser.errors_of(page)
    page.set_default_timeout(11000)
    try:
        await page.goto(f"{served}/console/#task:main:T-held", wait_until="domcontentloaded")
        card = page.locator("[data-card='task:main:T-held']").first
        assert not await card.locator("[data-action='cancel']").is_visible()  # действия спрятаны под «•••»
        await card.get_by_label("Действия с задачей").click()
        await card.locator("[data-action='cancel']").wait_for()
        # части, собранные из разных модулей, на месте (разметка — из task-*.js)
        assert await card.locator("[data-key='actions'] [data-action]").count() >= 1
        await card.locator("[data-key='owner-note'] > summary").filter(has_text="Написать").wait_for()
        await page.keyboard.press("Escape")
        assert not await card.locator(".task-menu").evaluate("e => e.open")
        details = card.locator("[data-key='details']")
        assert not await details.evaluate("e => e.open")  # длинное закрыто, пока его не попросили
        await details.locator("> summary").filter(has_text="Подробности").click()
        await card.get_by_role("heading", name="История").wait_for()
        assert await card.locator("ul.timeline").count() == 1
        assert await card.locator("[data-key='service'] > summary").text_content() == "Служебное"
        found = await page.evaluate("""async ([build, names]) => {
          const out = {};
          for (const name of names) {
            out[name] = Object.keys(await import(`./static/${build}/js/views/${name}`)).sort();
          }
          const {newest} = await import(`./static/${build}/js/views/task-reread.js`);
          const {taskView} = await import(`./static/${build}/js/views/task.js`);
          return {exports: out, seen: newest.has("main\\nT-held"), arity: taskView.length};
        }""", [pages.STATIC_VERSION, list(EXPORTS)])
        shown = await page.evaluate("""async (build) => {
          const {story} = await import(`./static/${build}/js/views/task-story.js`);
          const event = (id, agent, text, data) => ({id, at: "2026-12-27T10:00:00", kind: "metadata_updated", agent, text, data});
          return story([event(1, "office_dashboard", "Назначено: модель по требованиям ТЗ", {executor_model: "GPT-6"}),
            event(2, "office_dashboard", "Служебная правка", {action: "x"}), event(3, "dot", "Чужая правка", {executor_model: "GPT-6"}),
            event(4, "office_dashboard", null, {executor_model: "GPT-6"}),
            event(5, "office_dashboard", "Назначено: модель не указана", {executor_model: null}), event(6, "office_dashboard", "Ещё правка", null)]).textContent;
        }""", pages.STATIC_VERSION)
        assert "подбор исполнителя" in shown and "Назначено: модель по требованиям ТЗ" in shown
        assert "Назначено: модель не указана" in shown and "правка" not in shown and shown.count("подбор исполнителя") == 2
        # тот же экземпляр модуля, что у открытой карточки: отметка последнего события записана туда
        assert found == {"exports": {k: sorted(v) for k, v in EXPORTS.items()}, "seen": True, "arity": 2}
        assert not problems
    finally:
        await context.close()
