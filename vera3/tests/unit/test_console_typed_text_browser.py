"""Пульт, этап 8: набранный текст не пропадает при конце сессии, после действия в карточке, при обновлении
«Хода разбора» и при смене области правил диспетчера. Обе ширины: 375 и 1280."""
from __future__ import annotations

import asyncio
import re
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_browser import go, no_sideways_scroll, open_console
from test_console_slow_network_browser import LOCKED, REASON, STORE, Late, reread
from test_console_task_actions_browser import open_card
from test_console_vera_browser import STATS, pane
from test_inbox_i2_browser import SLA
from vera_shared.room import tasks

served = browser.served
chromium = browser.chromium
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("width", [375, 1280])]

# Все чтения и записи Пульта, кроме потока и подменённой Studio.
API = re.compile(r"/console/api/(?!stream|studio/)")
PROGRESS = re.compile(r"/console/api/vera/progress$")
ENDED = "Сессия закончилась"


async def refuse(route) -> None:
    await route.fulfill(status=401, json={"detail": "unauthorized"},
                        headers={"X-Vera-Session-Reason": "expired"})


async def card_of(chromium, served, width: int):
    page, _, card, sent = await open_card(chromium, served, "T-held")
    await card.get_by_label("Действия с задачей").click()  # меню закрыто: оно лежит поверх вопроса
    await page.set_viewport_size({"width": width, "height": browser.WIDTHS[width]})
    return page, card, sent


async def scroll_of(locator) -> int:
    """Прокрутка ближайшего прокручиваемого контейнера поля."""
    return await locator.evaluate("""el => {
      for (let n = el.parentElement; n; n = n.parentElement)
        if (n.scrollHeight > n.clientHeight + 1 && /auto|scroll/.test(getComputedStyle(n).overflowY)) return n.scrollTop;
      return document.scrollingElement.scrollTop;
    }""")


async def test_session_end_keeps_typed_text_under_one_notice(served, chromium, width):
    page, card, _ = await card_of(chromium, served, width)
    await page.evaluate("window.__sameTab = 1")
    ask = card.locator(".ask")
    answer = ask.get_by_label("Ответ", exact=True)
    await answer.fill("Черновик ответа")
    await page.route(API, refuse)

    # Фоновое чтение с 401: плашка поверх экрана, сам экран прежний.
    await reread(page)
    notice = page.locator("#session-lost")
    await expect(notice).to_have_count(1)
    await expect(notice).to_contain_text(ENDED)
    enter = notice.get_by_role("link", name="Войти")
    await expect(enter).to_have_attribute("target", "_blank")
    await reread(page)
    await expect(card.locator(".load-stale, .load-error")).to_have_count(0)
    await expect(answer).to_have_value("Черновик ответа")

    # Запись с 401: ошибка у формы, текст на месте, плашка всё ещё одна.
    await ask.get_by_role("button", name="Ответить").click()
    await expect(ask.get_by_role("alert").filter(has_text=ENDED)).to_be_visible()
    await expect(answer).to_have_value("Черновик ответа")
    await expect(page.locator("#session-lost")).to_have_count(1)
    assert await no_sideways_scroll(page)

    # Владелец вошёл в другой вкладке: плашка уходит, работа продолжается без перезагрузки.
    await page.unroute(API, refuse)
    await page.evaluate("dispatchEvent(new Event('focus'))")
    await expect(notice).to_have_count(0)
    await ask.get_by_role("button", name="Ответить").click()
    await expect(ask).to_have_count(0)
    await expect(card.locator(".story-text").filter(has_text="Черновик ответа").first).to_be_attached()
    assert await page.evaluate("window.__sameTab") == 1
    await page.context.close()


async def test_first_load_after_session_end_says_so_instead_of_loading(served, chromium, width):
    page, _ = await open_console(chromium, served, width)
    await page.locator("#dock").wait_for()
    await page.route(API, refuse)
    await page.evaluate("location.hash = '#task:main:T-held'")
    card = page.locator("[data-card='task:main:T-held']")
    note = card.get_by_role("status").filter(has_text=ENDED)
    await expect(note).to_be_visible()
    await expect(card.get_by_text("Загрузка…")).to_have_count(0)
    await expect(page.locator("#session-lost")).to_have_count(1)
    await reread(page)  # повторный отказ не добавляет второй текст
    await expect(note).to_have_count(1)
    assert await no_sideways_scroll(page)

    # После входа плашка уходит сама, экран читается заново одной кнопкой.
    await page.unroute(API, refuse)
    await page.evaluate("dispatchEvent(new Event('focus'))")
    await expect(page.locator("#session-lost")).to_have_count(0)
    if await note.count():
        await note.get_by_role("button", name="Обновить", exact=True).click()
    await expect(card.get_by_label("Ответ", exact=True)).to_be_visible()
    await expect(note).to_have_count(0)
    await page.context.close()


@pytest.mark.parametrize("reason", ["revoked", "unknown", None, "unexpected"])
async def test_session_denial_forgets_drafts(served, chromium, width, reason):
    page, card, _ = await card_of(chromium, served, width)
    answer = card.get_by_label("Ответ", exact=True)
    await answer.fill("Не сохранять")
    respond = asyncio.Event()

    async def deny(route):
        await respond.wait()
        headers = {} if reason is None else {"X-Vera-Session-Reason": reason}
        await route.fulfill(status=401, json={"detail": "unauthorized"}, headers=headers)

    await page.route(API, deny)
    try:
        await page.context.clear_cookies()
        # Wait for dispatch, then let the 401 navigate away from this document.
        await page.evaluate(f"""async () => {{
            const {{store, invalidate}} = await {STORE};
            invalidate();
            void store.topic('tasks', String(Math.random()));
            (await import(new URL('visible.js', document.querySelector('script[type=module][src]').src))).wakeShown('tasks');
        }}""")
    finally:
        respond.set()
    await page.get_by_text("Войти через Telegram", exact=True).wait_for()
    await expect(page.locator("#session-lost")).to_have_count(0)
    await expect(answer).to_have_count(0)
    await page.context.close()


async def test_answer_added_while_request_in_flight_remains(served, chromium, width):
    page, card, _ = await card_of(chromium, served, width)
    answer = card.get_by_label("Ответ", exact=True)
    started, resume = asyncio.Event(), asyncio.Event()

    async def delay(route):
        started.set()
        await asyncio.wait_for(resume.wait(), 10)
        await route.continue_()

    await page.route("**/api/tasks/main/T-held/answer", delay)
    await answer.fill("Отправлено")
    await card.get_by_role("button", name="Ответить", exact=True).click()
    await asyncio.wait_for(started.wait(), 10)
    await answer.fill("Следующая правка")
    resume.set()
    await expect(card.locator(".story-text").filter(has_text="Отправлено").first).to_be_attached()
    await expect(answer).to_have_value("Следующая правка")
    await expect(answer).to_have_attribute("readonly", "")
    await page.context.close()


@pytest.mark.parametrize("edited_answer", [False, True])
async def test_ambiguous_answer_keeps_other_reason_and_later_text(served, chromium, width, edited_answer):
    await tasks.release(room="main", task_id="T-held", agent="claude", fencing_token=1, status="blocked")
    page, card, _ = await card_of(chromium, served, width)
    ask = card.locator(".ask")
    answer = ask.get_by_label("Ответ", exact=True)
    await ask.get_by_text("Вопрос больше не актуален").click()
    reason = ask.get_by_label("Причина", exact=True)
    await reason.fill("Независимый черновик причины")
    await answer.fill("Отправленный ответ")
    await page.clock.install()
    late = Late(before=asyncio.Event())
    await page.route("**/api/tasks/main/T-held/answer", late)
    async with page.expect_request("**/api/tasks/main/T-held/answer"):
        await ask.get_by_role("button", name="Ответить", exact=True).click()
    if edited_answer:
        await answer.fill("Новый текст после отправки")
    late.before.set()
    await asyncio.wait_for(late.done.wait(), 10)
    await page.clock.run_for(31000)
    await expect(card.locator(".story-text").filter(has_text="Отправленный ответ").first).to_be_attached()
    await expect(ask).to_have_count(1)
    await expect(reason).to_have_value("Независимый черновик причины")
    await expect(reason).not_to_be_editable()
    await expect(answer).to_have_value("Новый текст после отправки" if edited_answer else "")
    assert len(late.bodies) == 1
    late.free.set()
    await page.context.close()


async def test_card_action_keeps_other_drafts_focus_and_scroll(served, chromium, width):
    page, card, sent = await card_of(chromium, served, width)
    ask = card.locator(".ask")
    answer = ask.get_by_label("Ответ", exact=True)
    reason = card.get_by_label(REASON)
    note = card.get_by_label("Комментарий", exact=True)
    await card.locator("[data-key=details] > summary").click()  # короткой карточке прокручивать нечего
    await card.get_by_label("Действия с задачей").click()
    await card.get_by_text("Написать", exact=True).click()
    await note.fill("Черновик замечания")
    await reason.fill("ждём поставщика")
    await answer.fill("Да, берём")
    await note.focus()
    before = await scroll_of(note)

    # Ответ ушёл: его поле исчезло вместе с вопросом, остальное набранное, фокус и прокрутка на месте.
    await ask.get_by_role("button", name="Ответить").evaluate("button => button.click()")
    await expect(ask).to_have_count(0)
    await expect(note).to_have_value("Черновик замечания")
    await expect(reason).to_have_value("ждём поставщика")
    await expect(note).to_be_focused()
    assert abs(await scroll_of(note) - before) <= 1

    # Смена статуса: отправленная причина очищена, замечание и фокус остаются.
    await card.locator("[data-action='pause']").evaluate("button => button.click()")
    await card.locator("[data-action='resume']").wait_for()
    await expect(reason).to_have_value("")
    await expect(note).to_have_value("Черновик замечания")
    await expect(note).to_be_focused()
    await expect(card.get_by_text(LOCKED)).to_have_count(0)
    assert abs(await scroll_of(note) - before) <= 1
    assert sent == [("pause", {"reason": "ждём поставщика"})]

    # Замечание сохранено: его поле пустое, форма снова готова, набранная причина цела.
    await reason.fill("проверю завтра")
    await card.get_by_role("button", name="Отправить").click()
    await expect(card.get_by_role("status").filter(has_text="Комментарий отправлен")).to_be_visible()
    await expect(note).to_have_value("")
    await expect(note).to_be_editable()
    await expect(card.locator(".comment-text").filter(has_text="Черновик замечания").first).to_be_attached()
    await expect(reason).to_have_value("проверю завтра")
    assert await no_sideways_scroll(page)
    await page.context.close()


async def test_progress_refresh_keeps_the_limit_being_edited(served, chromium, width):
    with patch("dashboard.console.vera.progress.get_stats", AsyncMock(return_value=STATS)):
        page, problems = await open_console(chromium, served, width)
        await page.clock.install()
        await go(page, "vera", "vera-progress")
        view = pane(page, "vera-progress")
        await view.get_by_text("Разбор идёт").wait_for()
        rate = view.get_by_label("Запросов в час")
        await rate.fill("120")
        async with page.expect_response(PROGRESS):
            await page.clock.run_for(31000)
        await expect(rate).to_have_value("120")
        await expect(rate).to_be_focused()
        # Владелец отвлёкся, не сохранив: правка всё равно его.
        await rate.blur()
        async with page.expect_response(PROGRESS):
            await page.clock.run_for(31000)
        await expect(rate).to_have_value("120")
        await expect(view.get_by_text("Разбор идёт")).to_be_visible()
        assert await no_sideways_scroll(page)
        assert problems == []
        await page.context.close()


async def open_rules(page):
    view = browser.view(page, "inbox")
    await view.get_by_role("button", name="Фильтры", exact=True).click()
    await view.get_by_text("Правила диспетчера", exact=True).click()
    return view, view.get_by_label("Правила диспетчера", exact=True), view.get_by_label("Область правил")


async def test_rule_draft_waits_for_its_scope(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": browser.WIDTHS[width]},
                                         reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    rules = {"": "Общие правила", "vera": "Правила Веры"}
    writes, dialogs = [], []

    async def inbox(route):
        request = route.request
        url = urlsplit(request.url)
        if url.path.endswith("/rules/projects"):
            await route.fulfill(json={"projects": [{"key": "vera", "label": "Вера"}]})
        elif url.path.endswith("/rules") and request.method == "PUT":
            key = request.post_data_json.get("project", "")
            writes.append((key, request.post_data_json["text"]))
            rules[key] = request.post_data_json["text"]
            await route.fulfill(json={"project": key or None, "text": rules[key]})
        elif url.path.endswith("/rules"):
            key = parse_qs(url.query).get("project", [""])[0]
            await route.fulfill(json={"project": key or None, "text": rules[key]})
        else:
            await route.fulfill(json={"sources": [], "next": None, "items": [], "owners": {},
                                      "counts": {}, "sla": SLA, "automation": {"enabled": True}})

    await context.route(re.compile(r"/console/api/inbox"), inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(7000)

    async def asked(dialog) -> None:  # подтверждений при смене области быть не должно
        dialogs.append(dialog.message)
        await dialog.dismiss()

    page.on("dialog", asked)
    try:
        await page.goto(f"{served}/console/#inbox")
        view, field, project = await open_rules(page)
        await expect(field).to_have_value(rules[""])
        await field.fill("Общие правила; банк важно")
        await project.select_option("vera")
        await expect(field).to_have_value("Правила Веры")
        await field.fill("Правила Веры; счета в память")

        await project.select_option("")
        await expect(field).to_have_value("Общие правила; банк важно")
        await expect(view.get_by_text("Правка не сохранена")).to_be_visible()
        await project.select_option("vera")
        await expect(field).to_have_value("Правила Веры; счета в память")
        assert writes == [] and dialogs == []

        await view.get_by_role("button", name="Сохранить правила").click()
        await view.get_by_text("Сохранено", exact=True).wait_for()
        assert writes == [("vera", "Правила Веры; счета в память")]
        await project.select_option("")
        await expect(field).to_have_value("Общие правила; банк важно")
        await project.select_option("vera")
        await expect(field).to_have_value("Правила Веры; счета в память")
        await expect(view.get_by_text("Правка не сохранена")).to_have_count(0)

        # Черновик только в памяти вкладки: в хранилище браузера его нет, новая страница его не знает.
        stored = await page.evaluate("JSON.stringify([Object.values(localStorage), Object.values(sessionStorage)])")
        assert "банк важно" not in stored
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
        await project.select_option("")
        await expect(field).to_have_value("Общие правила; банк важно")
        await field.fill("Общие правила")
        await project.select_option("vera")
        await expect(field).to_have_value(rules["vera"])
        await project.select_option("")
        await expect(field).to_have_value("Общие правила")
        await expect(view.get_by_text("Правка не сохранена")).to_have_count(0)
        await page.reload()
        view, field, _ = await open_rules(page)
        await expect(field).to_have_value("Общие правила")
        assert dialogs == []
    finally:
        await context.close()
