"""Карточка «Личный Zalo» в Chromium: приёмник подменён, настоящего QR и входа нет."""
from __future__ import annotations

import base64
import struct
import zlib

import pytest
import test_console_browser as browser
from dashboard.console import zalo_personal
from test_console_browser import open_connector, open_console, shot, view, window

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


def _png(size: int = 210) -> str:
    """Шахматная доска вместо кода: проверяется только рисование."""
    row = [bytes([0]) + bytes(255 * ((x // 10 + y // 10) % 2) for x in range(size)) for y in range(size)]

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    head = struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0)
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head)
                            + chunk(b"IDAT", zlib.compress(b"".join(row))) + chunk(b"IEND", b"")).decode()


@pytest.mark.parametrize("width", [375, 1280])
async def test_link_replace_and_disconnect(served, chromium, monkeypatch, width):
    now = {"state": "new", "linked": False}
    code = {"state": "pairing", "pairing": True, "remaining": 95, "image": _png()}
    polls, calls = [], []

    async def receiver(action, **_):
        if action == "status":
            return now
        calls.append(action)
        if action == "start" and now["linked"]:
            now.update(state="connecting")
        elif action == "start":
            return {**code, "state": "connecting", "image": None}
        elif action == "poll":
            answer = polls.pop(0) if polls else code
            now.update({k: answer[k] for k in ("state", "linked") if k in answer})
            return answer
        elif action == "disconnect":
            now.update(state="new", linked=False)
            return {**now, "check_phone": True}
        return now

    monkeypatch.setenv("ZALO_SOCKET", "/fixture")
    monkeypatch.setattr(zalo_personal, "call", receiver)
    page, errors = await open_console(chromium, served, width, "#connectors")
    page.set_default_timeout(9000)
    section = view(page, "connectors")

    async def press(where, text):
        await where.get_by_role("button", name=text, exact=True).click()

    panel = await open_connector(page, "zalo")
    await panel.get_by_text("в строке «Личный Zalo»", exact=False).wait_for()
    if width == 375:
        await window(page, "office").get_by_role("button", name="Закрыть карточку").click()
    panel = await open_connector(page, "zalo_personal")
    status = panel.locator(".cn-status")
    await status.get_by_text("Выключен", exact=True).wait_for()
    await panel.get_by_text("может ограничить или заблокировать", exact=False).wait_for()
    assert not calls, "opening the card does not contact Zalo"
    await shot(page, f"{width}-zalo-personal")

    await press(panel, "Подключить личный Zalo")
    await shot(page, f"{width}-zalo-personal-form")
    assert not calls, "the form asks for no code by itself"
    await press(panel, "Показать QR-код")
    canvas = panel.get_by_role("img", name="QR-код для входа в Zalo")
    await canvas.wait_for()
    assert await canvas.evaluate("el => el.getContext('2d').getImageData(21, 21, 1, 1).data[0]") == 0
    assert await section.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    await shot(page, f"{width}-zalo-personal-qr")
    await press(panel, "Отменить")
    await panel.wait_for()
    assert calls[-1] == "cancel"

    await press(panel, "Подключить личный Zalo")
    polls += [{"state": "scanned", "pairing": True, "remaining": 80},
              {"state": "connected", "linked": True, "pairing": False}]
    await press(panel, "Показать QR-код")
    await panel.get_by_text("Подтвердите вход на телефоне", exact=False).wait_for()
    assert not await canvas.count()
    await panel.get_by_text("Личный Zalo подключён", exact=False).wait_for()
    await press(panel, "Назад")
    await status.get_by_text("Подключён", exact=True).wait_for()
    await shot(page, f"{width}-zalo-personal-on")

    now.update(state="replaced")
    await press(panel, "Проверить статус")
    await status.get_by_text("На паузе", exact=True).wait_for()
    await press(panel, "Подключить сейчас")
    await status.get_by_text("Проверяется", exact=True).wait_for()
    now.update(state="connected")
    await press(panel, "Проверить статус")
    await status.get_by_text("Подключён", exact=True).wait_for()
    await press(panel, "Отключить")
    await press(panel, "Отмена")
    assert "disconnect" not in calls
    await press(panel, "Отключить")
    await panel.get_by_role("button", name="Подтвердить отключение").scroll_into_view_if_needed()
    await shot(page, f"{width}-zalo-personal-off")
    await press(panel, "Подтвердить отключение")
    await status.get_by_text("Выключен", exact=True).wait_for()
    await panel.get_by_text("завершите сеанс на телефоне", exact=False).wait_for()
    assert not errors
    await page.context.close()
