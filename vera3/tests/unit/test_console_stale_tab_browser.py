"""Код действия не загрузился: в старой вкладке — «Пульт обновился» с кнопкой, без связи — нейтральная подсказка.

Ошибка самого действия (модуль загрузился, но действие отказало) показывается как раньше, без подсказки.
Проверяются два места: `show` в `views/context.js` и запуск редактора агента в `views/agent-management.js`.
"""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_browser import open_console

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

STALE = "Пульт обновился. Обновите страницу"
LOST = "Не удалось загрузить. Обновите страницу"
KIT = re.compile(r"/static/js/kit\.js\?check=\d+$")  # только проверка сборки, не сам модуль
BROKER = re.compile(r"/static/js/views/broker\.js(\?|$)")
AGENTS = re.compile(r"/static/js/views/agents\.js(\?|$)")
JOB = """async () => {
  const {studioContext} = await import('./static/js/views/context.js');
  const ctx = studioContext({focus: () => 'broker', windows: new Map([['broker', {section: 'usage'}]])}, {task() {}});
  await ctx.job('1', 1);
}"""


def failing(name: str, message: str):
    async def handler(route) -> None:
        await route.fulfill(content_type="text/javascript",
                            body=f"export function {name}() {{ throw new Error({message!r}); }}")
    return handler


async def ready(served, chromium):
    page, _ = await open_console(chromium, served, 1280)
    await page.locator("#dock [data-id='broker']").wait_for()
    return page


async def another_build(page) -> None:
    """Проверка сборки: сервер больше не отдаёт код этой вкладки. Модуль в памяти страницы уже есть."""
    await page.route(KIT, lambda route: route.fulfill(status=404, body=""))


async def create_agent(page, before=None) -> None:
    # Подключаем только меню. В полном окне Брокер может уже держать редактор в кеше модулей.
    await page.evaluate("""async () => {
        const {createActions} = await import('./static/js/views/agent-management.js');
        const actions = createActions({profiles: [], hubs: []}, {studio: {}}, () => {});
        actions.dataset.probe = '';
        document.body.prepend(actions);
    }""")
    actions = page.locator(".ag-create[data-probe]")
    await actions.locator("summary").dispatch_event("click")
    create = actions.get_by_role("button", name="Создать агента", exact=True)
    await expect(create).to_be_visible()
    if before:
        await before(page)
    await create.dispatch_event("click")


async def test_job_card_on_stale_tab_offers_reload(served, chromium):
    page = await ready(served, chromium)
    await page.evaluate("() => import('./static/js/views/context.js')")
    await another_build(page)
    await page.route(BROKER, lambda route: route.abort())
    await page.evaluate(JOB)
    toast = page.locator("#toast")
    await expect(toast).to_contain_text(STALE)
    reload = toast.get_by_role("button", name="Обновить страницу")
    await expect(reload).to_be_visible()
    await page.wait_for_timeout(3600)  # обычное сообщение уже исчезло бы, подсказка остаётся
    await expect(toast).to_be_visible()
    async with page.expect_navigation():
        await reload.click()


async def test_job_card_error_is_shown_as_is(served, chromium):
    page = await ready(served, chromium)
    await page.route(BROKER, failing("jobCard", "Запуск не найден"))
    await page.evaluate(JOB)
    toast = page.locator("#toast")
    await expect(toast).to_have_text("Запуск не найден")
    await expect(toast.get_by_role("button")).to_have_count(0)


async def test_create_agent_on_stale_tab_offers_reload(served, chromium):
    page = await ready(served, chromium)
    await page.route(AGENTS, lambda route: route.abort())
    await create_agent(page, another_build)
    toast = page.locator("#toast")
    await expect(toast).to_contain_text(STALE)
    await expect(toast.get_by_role("button", name="Обновить страницу")).to_be_visible()


async def test_create_agent_error_is_shown_as_is(served, chromium):
    page = await ready(served, chromium)
    await page.route(AGENTS, failing("editAgent", "Нет прав на создание агента"))
    await create_agent(page)
    toast = page.locator("#toast")
    await expect(toast).to_have_text("Нет прав на создание агента")
    await expect(toast.get_by_role("button")).to_have_count(0)


async def test_lost_connection_is_not_called_an_update(served, chromium):
    page = await ready(served, chromium)
    loads = []
    page.on("request", lambda request: loads.append(request.url) if AGENTS.search(request.url) else None)
    await page.route(AGENTS, lambda route: route.abort())
    await create_agent(page)
    toast = page.locator("#toast")
    await expect(toast).to_contain_text(LOST)
    await expect(toast).not_to_contain_text("Пульт обновился")
    await expect(toast.get_by_role("button", name="Обновить страницу")).to_be_visible()
    assert len(loads) == 1  # действие само не повторяется


async def test_reload_asks_before_dropping_typed_text(served, chromium):
    page = await ready(served, chromium)
    await page.evaluate("""async () => {
      const field = document.body.appendChild(document.createElement('textarea'));
      field.value = 'черновик';
      window.kept = true;
      await (await import('./static/js/kit.js')).loadFailed();
    }""")
    asked = []

    async def refuse(dialog) -> None:
        asked.append(dialog.message)
        await dialog.dismiss()

    page.on("dialog", refuse)
    await page.locator("#toast").get_by_role("button", name="Обновить страницу").click()
    assert asked and await page.evaluate("window.kept")


async def test_next_message_replaces_the_hint(served, chromium):
    page = await ready(served, chromium)
    await page.evaluate("""async () => {
      const kit = await import('./static/js/kit.js');
      await kit.loadFailed();
      kit.toast('Сохранено', 'success');
    }""")
    toast = page.locator("#toast")
    await expect(toast).to_have_text("Сохранено")
    await expect(toast.get_by_role("button")).to_have_count(0)
    assert await toast.get_attribute("data-stale") is None


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [375, 1280])
async def test_hint_fits_the_screen(served, chromium, width, theme):
    page, _ = await open_console(chromium, served, width)
    await page.locator("#dock button").first.wait_for()
    await page.evaluate("""async theme => {
      document.body.classList.toggle('dark', theme === 'dark');
      await (await import('./static/js/kit.js')).loadFailed();
    }""", theme)
    button = page.locator("#toast").get_by_role("button", name="Обновить страницу")
    await expect(button).to_be_visible()
    box = await page.locator("#toast").bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    await browser.shot(page, f"stale-hint-{width}-{theme}")
