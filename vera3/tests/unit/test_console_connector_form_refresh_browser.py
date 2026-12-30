"""Форма коннектора: фоновое обновление экрана не стирает набранное. Данные вымышленные."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
READ = re.compile(r"/console/api/connectors$")


@pytest.mark.parametrize("width", [375, 1280])
async def test_open_listener_form_keeps_typed_text_on_background_refresh(served, chromium, width):
    """Сломать: в refresh (connectors.js) убрать из первого условия `(view.editing && body)`.
    Часы страницы сдвигаются, чтобы условие «читали меньше 30 с назад» не прикрывало поломку."""
    page, errors = await browser.open_console(chromium, served, width, "#connectors")
    reads: list[str] = []
    page.on("request", lambda request: reads.append(request.url) if request.method == "GET" and READ.search(request.url) else None)
    screen = browser.view(page, "connectors")

    async def background() -> None:
        """Фоновое обновление экрана: то же, что делает Пульт сам."""
        await page.evaluate("() => { const now = Date.now; Date.now = () => now() + 31000; }")
        await page.evaluate("async () => (await import('./static/js/desk.js')).refreshAll?.({keepInput:true})")

    try:
        await expect(screen.locator(".cn-row[data-key='listener']")).to_be_visible()
        # Проверка самой проверки: без открытой формы возврат читает данные.
        before = len(reads)
        async with page.expect_request(READ):
            await away_and_back()
        assert len(reads) > before

        await screen.get_by_role("button", name="Добавить Listener").click()
        code = screen.get_by_label("Код установки")
        name = screen.get_by_label("Имя устройства")
        await code.fill("0123456789abcdef0123456789abcdef")
        await name.fill("Ноутбук для проверки")
        await code.evaluate("el => { el.closest('form').probe = 'same form'; }")
        before = len(reads)
        await away_and_back()
        await page.wait_for_load_state("networkidle")
        await expect(code).to_have_value("0123456789abcdef0123456789abcdef")
        await expect(name).to_have_value("Ноутбук для проверки")
        assert await code.evaluate("el => el.closest('form').probe") == "same form"
        assert len(reads) == before  # пока форма открыта, список не перечитывается и не перерисовывается
        assert errors == []
    finally:
        await page.context.close()
