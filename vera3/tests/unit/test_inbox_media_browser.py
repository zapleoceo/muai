"""Private inbox against synthetic SQLite events, with no external reads."""
from __future__ import annotations

import base64
import re
from datetime import timedelta

import pytest
import test_console_browser as browser
from dashboard.console.inbox import mail_parts, media_source
from test_inbox_dispatch import add, event
from test_inbox_message import telegram
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def sample(page):
    # A distinctive synthetic landscape makes a broken or cropped preview obvious.
    return await page.evaluate("""() => {
      const el = document.createElement("canvas"); el.width = 720; el.height = 360;
      const c = el.getContext("2d"), sky = c.createLinearGradient(0,0,0,330);
      sky.addColorStop(0,"#58aaba"); sky.addColorStop(.7,"#fce2b9");
      c.fillStyle=sky; c.fillRect(0,0,720,360);
      c.fillStyle="#fff6d8"; c.beginPath(); c.arc(530,108,52,0,7); c.fill();
      for (let i=0;i<3;i++) {
        c.fillStyle=["#73a4a0","#3b7881","#154562"][i]; c.beginPath(); c.moveTo(0,360);
        for (let x=0;x<=720;x++) c.lineTo(x,162+65*i+41*Math.sin(x/74+i)+12*Math.cos(x/23+i));
        c.lineTo(720,360); c.fill();
      }
      return el.toDataURL("image/jpeg").split(",")[1];
    }""")


@pytest.mark.parametrize("width", [375, 1280])
async def test_private_inbox_files(served, chromium, sqlite_db, monkeypatch, width):
    photo = telegram()
    photo.content_text = "Вид с перевала перед закатом."
    mail = event(2, source="gmail", account="demo@example.invalid")
    mail.content_text = "Маршрут на выходные и фотография с обзорной площадки."
    absent = event(3, source="whatsapp", meta={"files": ["Программа.pdf"]})
    absent.content_text = "Программа встречи на субботу."
    denied = telegram(4, msg_id=56)
    denied.content_text = "Фотография с прогулки."
    await add(sqlite_db, photo, mail, absent, denied)
    calls = []

    async def headers(_):
        return {}

    async def source(method, url, **options):
        calls.append(url)
        if url.endswith("/media/download"):
            if options["json"]["msg_id"] == 56:
                raise media_source.Unavailable
            return {"b64": image, "mime": "image/jpeg"}
        assert url.endswith("/messages/2")
        return {"id": "2", "payload": {"parts": [
            {"mimeType": "image/jpeg", "filename": "Перевал.jpg", "body": {"data": image}},
            {"mimeType": "text/plain", "filename": "Маршрут.txt",
             "body": {"data": base64.b64encode(b"trail").decode(), "size": 5}},
        ]}}

    monkeypatch.setattr(media_source, "request_json", source)
    monkeypatch.setattr(mail_parts, "_headers", headers)
    page, _ = await browser.open_console(chromium, served, width, "#inbox")
    image = await sample(page)
    view = browser.view(page, "inbox")
    await view.get_by_role("button", name="Лента", exact=True).click()
    card = view.locator('.inbox-item[data-id="2"]')
    await card.wait_for()
    assert not calls and not await view.get_by_text("Открыть в Вере").count()
    await card.locator("summary").click()
    await card.locator("img").evaluate("el => el.decode()")
    assert await card.locator("img").evaluate("el => el.naturalWidth") == 720
    await card.evaluate("el => el.scrollIntoView({block:'start'})")
    assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert await browser.no_sideways_scroll(page)
    await browser.shot(page, f"{width}-attachment-gmail")
    link = card.get_by_role("link", name="Маршрут.txt")
    assert await link.get_attribute("href") == "api/inbox/2/files/1"
    async with page.expect_download() as download:
        await link.click()
    received = await download.value
    assert received.suggested_filename == "Маршрут.txt"
    assert (await received.path()).read_bytes() == b"trail"
    await page.route(re.compile(r"/inbox/2/files/1$"), lambda r: r.fulfill(status=403))
    await link.click()
    await card.get_by_text("Файл недоступен", exact=False).wait_for()
    await browser.shot(page, f"{width}-attachment-denied")
    await card.locator("summary").click()
    await card.locator("img").wait_for(state="detached")
    for ident in ("1", "3", "4"):
        item = view.locator(f'.inbox-item[data-id="{ident}"]')
        await item.locator("summary").click()
        if ident == "1":
            await item.locator("img").evaluate("el => el.decode()")
        elif ident == "3":
            await item.get_by_text("Программа.pdf").wait_for()
            assert not await item.locator(".inbox-file a").count()
        else:
            await item.get_by_text("Предпросмотр недоступен").wait_for()
        await item.evaluate("el => el.scrollIntoView({block:'start'})")
        await browser.shot(page, f"{width}-attachment-{ident}")
        await item.locator("summary").click()
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_open_archived_message_by_id(served, chromium, sqlite_db, width):
    ident = 9007199254740993
    old = event(ident, source="whatsapp", at=utc_naive_now() - timedelta(days=45))
    old.content_text = "Архивное сообщение по прямой ссылке"
    old.transcript_text = "Тестовая стенограмма"
    await add(sqlite_db, old, event(5, source="whatsapp"))
    page, problems = await browser.open_console(chromium, served, width, f"#event:{ident}")
    page.set_default_timeout(6500)
    try:
        card = page.locator(f"[data-card='event:{ident}']")
        await card.get_by_text(old.content_text, exact=True).wait_for()
        await card.get_by_text("Стенограмма", exact=True).click()
        await card.get_by_text(old.transcript_text, exact=True).wait_for()
        assert page.url.endswith(f"#event:{ident}")
        assert await browser.no_sideways_scroll(page)
        await page.reload()
        await card.get_by_text(old.content_text, exact=True).wait_for()
        await page.keyboard.press("Escape")
        await page.wait_for_function("location.hash === '#inbox'")
        await browser.view(page, "inbox").get_by_role("button", name="Лента", exact=True).click()
        row = page.locator(".inbox-item[data-id='5']")
        await row.locator("summary").click()
        await row.get_by_text("Открыть сообщение", exact=True).click()
        await page.locator("[data-card='event:5']").get_by_text("private 5", exact=True).wait_for()
        assert not problems
    finally:
        await page.context.close()


@pytest.mark.parametrize(("fragment", "expected"), [
    ("#broker-admin", "#broker-admin"), ("#pool", "#pool"),
    ("#usage", "#usage"), ("#models", "#models"), ("#jobs", "#jobs"),
    ("#queues", "#queues"), ("#broker-requests", "#broker-requests"), ("#broker-subscriptions", "#broker-subscriptions"),
    ("#broker-admin?next=https://invalid.example", ""),
    ("#broker-admin:other", ""),
])
async def test_broker_link_survives_login(served, chromium, fragment, expected):
    from dashboard.console import session

    context = await chromium.new_context(viewport={"width": 1280 if fragment == "#pool" else 375, "height": 740})
    try:
        await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
        page = await context.new_page()
        page.set_default_timeout(15000)
        await page.goto(f"{served}/console/{fragment}")
        await page.evaluate("document.querySelector('a').addEventListener('click', e=>e.preventDefault())")
        await page.get_by_text("Войти через Telegram").click()
        assert (await page.evaluate("sessionStorage.getItem('office.returnCard')") or "") == expected
        if not expected:
            return
        await context.add_cookies([{"name": session.NONCE_COOKIE, "value": "test-link", "url": served}])
        code = session.issue_code(session.state_of("test-link"))
        await page.goto(f"{served}/console/auth/callback#code={code}")
        app = browser.window(page, "broker")
        titles = {"#usage": "Расходы API", "#models": "Каталог моделей", "#jobs": "Запуски агентов",
                  "#pool": "Провайдеры", "#queues": "Цепочки Брокера", "#broker-requests": "Запросы",
                  "#broker-subscriptions": "Подписки"}
        if expected in titles:
            await app.get_by_role("heading", name=titles[expected], exact=True).wait_for()
        else:
            await app.get_by_role("heading", name="Проекты и лимиты").wait_for()
        assert page.url.endswith("/console/" + expected)
        assert not await page.locator("iframe").count()
        assert not await page.evaluate("sessionStorage.getItem('office.returnCard')")
    finally:
        await context.close()


async def test_message_link_survives_login(served, chromium, sqlite_db):
    from dashboard.console import session

    await add(sqlite_db, event(72, source="whatsapp"))
    context = await chromium.new_context(viewport={"width": 375, "height": 740})
    try:
        page = await context.new_page()
        page.set_default_timeout(6500)
        await page.goto(f"{served}/console/#event:72")
        await page.evaluate("document.querySelector('a').addEventListener('click', e=>e.preventDefault())")
        await page.get_by_text("Войти через Telegram").click()
        await context.add_cookies([{"name": session.NONCE_COOKIE, "value": "test-card", "url": served}])
        code = session.issue_code(session.state_of("test-card"))
        await page.goto(f"{served}/console/auth/callback#code={code}")
        await page.locator("[data-card='event:72']").get_by_text("private 72", exact=True).wait_for()
        assert page.url.endswith("/console/#event:72")
        assert not await page.evaluate("sessionStorage.getItem('office.returnCard')")
    finally:
        await context.close()
