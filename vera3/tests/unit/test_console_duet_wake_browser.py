"""Поле «Будильник Duet» в настоящем браузере; вызов облачной задачи подменён."""
from __future__ import annotations

from datetime import timedelta

import pytest
import test_console_browser as browser
from test_console_browser import open_console, shot, view
from test_dot_subscription import subscribe
from vera_shared import duet_wake
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_save_then_check(served, chromium, monkeypatch, width):
    texts: list[str] = []
    replies = [401, 200]

    async def fire(target: duet_wake.WakeTarget, text: str) -> int:
        texts.append(text)
        return replies.pop(0)

    monkeypatch.setenv("PULT_MCP_KEY", "ab" * 32)
    monkeypatch.delenv("DUET_WAKE_ROUTINE", raising=False)
    monkeypatch.setattr(duet_wake, "fire", fire)
    if width == 1280:
        await subscribe("console", utc_naive_now() + timedelta(days=10))
    page, errors = await open_console(chromium, served, width, "#connectors")
    section = view(page, "connectors").locator("[data-section='duet-wake']")
    await section.get_by_text("Не настроен.").wait_for()
    status = "Подписка DOT на сообщения действует до" if width == 1280 else "У DOT нет действующей подписки"
    await section.get_by_text(status).wait_for()
    check = section.get_by_role("button", name="Проверить")
    assert await check.is_disabled()
    key = section.get_by_label("Ключ", exact=True)
    assert await key.get_attribute("type") == "password"
    await section.get_by_label("Адрес вызова").fill("trig_01ABC")
    await key.fill("".join(('sk-ant-o', 'at01-012', '3456789a', 'bcdef')))
    await view(page, "connectors").get_by_role("button", name="Обновить статус").click()
    assert await key.input_value()
    await section.get_by_role("button", name="Сохранить").click()
    await section.get_by_text("Сохранено.", exact=False).wait_for()
    await section.get_by_text("Включён, сохранён", exact=False).wait_for()
    assert not await key.input_value()
    await check.click()
    await section.get_by_text("Ключ не подошёл", exact=False).wait_for()
    await check.click()
    await section.get_by_text("Вызов принят", exact=False).wait_for()
    assert texts == ["проверка", "проверка"]
    await section.scroll_into_view_if_needed()
    await shot(page, f"{width}-duet-wake")
    assert await view(page, "connectors").evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not [e for e in errors if "status of 422" not in e]
