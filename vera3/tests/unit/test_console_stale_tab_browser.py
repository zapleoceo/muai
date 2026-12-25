"""Старая вкладка после выкладки: код действия не загрузился — подсказка «Пульт обновился» с кнопкой.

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
BROKER = re.compile(r"/static/js/views/broker\.js(\?|$)")
AGENTS = re.compile(r"/static/js/views/agents\.js(\?|$)")
JOB = """async () => {
  const {studioContext} = await import('./static/js/views/context.js');
  const ctx = studioContext({focus: () => 'broker', windows: new Map()}, {task() {}});
  await ctx.job('1', 1);
}"""
CREATE = """async () => {
  const {connectedAgents} = await import('./static/js/views/agent-management.js');
  const registry = {controls: () => null, visible: () => false, entries: () => [], editor: () => null};
  const section = connectedAgents({managed: [], profiles: [], hubs: []}, {studio: {}},
    () => {}, () => {}, new Map(), null, registry);
  section.dataset.probe = '';
  document.body.append(section);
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


async def create_agent(page) -> None:
    await page.evaluate(CREATE)
    await page.locator("[data-probe]").get_by_role("button", name="Создать агента").dispatch_event("click")


async def test_job_card_on_stale_tab_offers_reload(served, chromium):
    page = await ready(served, chromium)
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
    await create_agent(page)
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


async def test_next_message_replaces_the_hint(served, chromium):
    page = await ready(served, chromium)
    await page.evaluate("""async () => {
      const kit = await import('./static/js/kit.js');
      kit.staleBuild();
      kit.toast('Сохранено', 'success');
    }""")
    toast = page.locator("#toast")
    await expect(toast).to_have_text("Сохранено")
    await expect(toast.get_by_role("button")).to_have_count(0)
    assert await toast.get_attribute("data-stale") is None
