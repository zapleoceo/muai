"""Поле «Будильник Duet» в настоящем браузере; вызов облачной задачи подменён."""
from __future__ import annotations

from datetime import timedelta

import pytest
import test_console_browser as browser
from test_console_browser import open_connector, open_console, shot, view, window
from test_dot_subscription import subscribe
from vera_shared import duet_wake
from vera_shared.office import cloud_launchers
from vera_shared.office.cloud_launchers import Reply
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
    screen, office = view(page, "connectors"), window(page, "office")
    await screen.get_by_text("Служебное", exact=True).click()
    status = "Подписка DOT на сообщения действует до" if width == 1280 else "У DOT нет действующей подписки"
    dot = await open_connector(page, "duet-dot")
    await dot.get_by_text(status).wait_for()
    await office.get_by_role("button", name="Закрыть карточку").click()
    section = await open_connector(page, "duet-wake")
    await section.get_by_text("Не настроен.").wait_for()
    check = section.get_by_role("button", name="Проверить")
    assert await check.is_disabled()
    key = section.get_by_label("Ключ", exact=True)
    assert await key.get_attribute("type") == "password"
    await section.get_by_label("Адрес вызова").fill("trig_01ABC")
    await key.fill("".join(('sk-ant-o', 'at01-012', '3456789a', 'bcdef')))
    await office.get_by_role("button", name="Обновить раздел", exact=True).click()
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
    assert await screen.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not [e for e in errors if "status of 422" not in e]


@pytest.mark.parametrize("width", [375, 1280])
async def test_cloud_records(served, chromium, monkeypatch, width):
    replies = [Reply(401), Reply(200)]

    async def fire(launcher: cloud_launchers.Launcher, text: str) -> Reply:
        return replies.pop(0)

    monkeypatch.setenv("PULT_MCP_KEY", "ab" * 32)
    monkeypatch.setattr(cloud_launchers, "fire", fire)
    page, errors = await open_console(chromium, served, width, "#connectors")
    screen = view(page, "connectors")
    await screen.get_by_text("Служебное", exact=True).click()
    section = await open_connector(page, "cloud-pickup")
    await section.get_by_text("Не настроены.").wait_for()
    key = section.get_by_label("Ключ", exact=True)
    for name in ("Claude", "Claude 2"):
        await section.get_by_label("Имя", exact=True).fill(name)
        await section.get_by_label("Адрес вызова").fill("trig_01ABC")
        await key.fill("".join(('sk-ant-o', 'at01-012', '3456789a', 'bcdef')))
        await section.get_by_role("button", name="Сохранить").click()
        await section.get_by_role("button", name=f"Проверить: {name}", exact=True).wait_for()
        assert not await key.input_value()
    check = section.get_by_role("button", name="Проверить: Claude 2")
    await check.click()
    await section.get_by_text("Ключ не подошёл", exact=False).wait_for()
    await check.click()
    await section.get_by_text("Вызов принят", exact=False).wait_for()
    await shot(page, f"{width}-cloud-pickup")
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    await section.get_by_role("button", name="Убрать: Claude 2").click()
    await section.get_by_text("Запись убрана.").wait_for()
    assert await section.get_by_role("listitem").count() == 1
    assert not [e for e in errors if "status of 422" not in e]
