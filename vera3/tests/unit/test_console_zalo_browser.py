"""Изолированный Chromium и синтетический ответ провайдера без открытия внешней страницы."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
import test_console_browser as browser
from dashboard.console import zalo_service as oa
from test_console_browser import open_console, shot, view

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_oa_lifecycle(served, chromium, monkeypatch, width):
    now = oa.utc_naive_now()
    monkeypatch.setattr(oa, "utc_naive_now", lambda: now)
    started, resume = asyncio.Event(), asyncio.Event()
    outcomes = ["timeout", "denied", "verified", "verified", "verified"]
    dummy = "fixture-" + "a" * 35

    async def provider(token):
        assert token == dummy
        started.set()
        await resume.wait()
        return outcomes.pop(0)

    monkeypatch.setattr(oa, "_probe", provider)
    page, errors = await open_console(chromium, served, width, "#connectors")
    section = view(page, "connectors")
    panel = section.locator('[data-connector="zalo"]')
    await section.get_by_role("combobox").select_option("zalo")
    await panel.get_by_text("Личный Zalo", exact=True).wait_for()
    await panel.get_by_text("OA · Не подключён").wait_for()
    await shot(page, f"{width}-zalo")

    async def click(text):
        await section.get_by_role("button", name=text, exact=True).click()

    async def fill():
        field = section.get_by_label("OA Access Token", exact=True)
        assert await field.get_attribute("type") == "password"
        await field.fill(dummy)

    await click("Подключить OA")
    await fill()
    await click("Отмена")
    assert not started.is_set()
    await click("Подключить OA")
    assert await section.get_by_role("heading", name="Подключение Zalo OA").evaluate(
        "el => el.getBoundingClientRect().top >= 0")
    await shot(page, f"{width}-zalo-form")
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not await section.locator("input").input_value()
    await fill()
    await click("Проверить и сохранить")
    await section.get_by_text("Проверяем…", exact=True).wait_for()
    assert await section.locator("button[type=submit]").is_disabled()
    assert not await section.locator("input").input_value()
    resume.set()
    await section.get_by_text("Zalo не ответил", exact=False).wait_for()
    await fill()
    await click("Повторить проверку")
    await section.get_by_text("Zalo отклонил доступ", exact=False).wait_for()
    await fill()
    await click("Повторить проверку")
    await panel.get_by_text("OA · Подключён").wait_for()
    await click("Проверить доступ")
    await click("Проверить сейчас")
    await panel.get_by_text("OA · Подключён").wait_for()
    now += timedelta(hours=26)
    await click("Обновить статус")
    await panel.get_by_text("OA · Нужен повторный вход").wait_for()
    assert not await panel.get_by_text("Проверить доступ", exact=True).count()
    dummy = "fixture-" + "b" * 35
    await click("Переподключить OA")
    await fill()
    await click("Проверить и сохранить")
    await panel.get_by_text("OA · Подключён").wait_for()
    await click("Отозвать в Вере")
    await click("Отмена")
    await panel.get_by_text("OA · Подключён").wait_for()
    await click("Отозвать в Вере")
    await click("Подтвердить отзыв")
    await panel.get_by_text("OA · Отключён").wait_for()
    assert not (await oa.zalo_summary())["stored"]
    assert not outcomes and not errors
    assert dummy not in await page.content()
    await page.context.close()
