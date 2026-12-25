"""Пульт на плохой сети: у записи есть срок и честный текст, раздел говорит, почему не открылся, прежние данные помечены."""
from __future__ import annotations

import asyncio
import contextlib
import re

import pytest
import test_console_browser as browser
from playwright.async_api import Error, expect
from test_console_browser import no_sideways_scroll, open_console, view, window
from test_console_task_actions_browser import open_card

served = browser.served
chromium = browser.chromium
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("width", [375, 1280])]

UNKNOWN = "Ответа нет. Действие могло выполниться, проверьте карточку"
JOURNAL = re.compile(r"/js/views/office-journal\.js(\?|$)")
OVERVIEW = re.compile(r"/console/api/overview$")
BOARD = re.compile(r"/console/api/queue/(board|changes)")
KIT = re.compile(r"/js/kit\.js\?check=\d+$")


# Модуль самой страницы: по адресу без сборки браузер завёл бы второй экземпляр.
STORE = "import(new URL('store.js', document.querySelector('script[type=module][src]').src))"


class Held:
    """Запрос дошёл до сервера, ответа нет, пока тест его не отпустит."""

    def __init__(self) -> None:
        self.free = asyncio.Event()
        self.seen: list = []

    async def __call__(self, route) -> None:
        self.seen.append(route.request)
        await self.free.wait()
        with contextlib.suppress(Error):  # страница уже ушла или запрос отменён
            await route.continue_()


async def task_card(chromium, served, width: int):
    page, _, card, sent = await open_card(chromium, served, "T-held")
    await page.set_viewport_size({"width": width, "height": browser.WIDTHS[width]})
    await page.clock.install()
    return page, card, sent


async def test_write_without_answer_ends_and_is_not_repeated(served, chromium, width):
    page, card, sent = await task_card(chromium, served, width)
    held = Held()
    await page.route("**/actions/pause", held)
    pause = card.locator("[data-action='pause']")
    async with page.expect_request("**/actions/pause"):
        await pause.click()
    await page.clock.run_for(24000)
    await expect(card.get_by_text(UNKNOWN)).to_have_count(0)
    await page.clock.run_for(7000)
    await expect(card.get_by_text(UNKNOWN)).to_be_visible()
    await expect(pause).to_be_enabled()
    await page.clock.run_for(60000)
    assert [action for action, _ in sent] == ["pause"]
    assert await no_sideways_scroll(page)
    held.free.set()


async def test_gateway_error_on_write_does_not_promise_a_failure(served, chromium, width):
    page, card, _ = await task_card(chromium, served, width)
    await page.route("**/actions/pause", lambda route: route.fulfill(status=504, body="<html>gateway</html>"))
    await card.locator("[data-action='pause']").click()
    await expect(card.get_by_text(UNKNOWN)).to_be_visible()


async def test_note_repeated_by_hand_keeps_its_key(served, chromium, width):
    page, card, _ = await task_card(chromium, served, width)
    held = Held()
    await page.route("**/notes", held)
    field = card.get_by_label("Замечание", exact=True)
    if not await field.is_visible():
        await card.locator("details", has=page.get_by_label("Замечание", exact=True)).locator("summary").first.click()
    await field.fill("Проверить на телефоне")
    save = card.get_by_role("button", name="Сохранить замечание")
    async with page.expect_request("**/notes"):
        await save.click()
    await page.clock.run_for(31000)
    await expect(card.get_by_text(UNKNOWN)).to_be_visible()
    held.free.set()
    async with page.expect_response("**/notes") as saved:
        await save.click()
    assert (await saved.value).ok
    keys = [request.post_data_json["client_id"] for request in held.seen]
    assert len(keys) == 2 and keys[0] == keys[1]


async def test_vera_search_may_answer_after_a_minute(served, chromium, width):
    page, _ = await open_console(chromium, served, width, "#vera-search")
    held = Held()
    await page.route("**/api/vera/search", held)
    await page.get_by_role("searchbox", name="Вопрос").fill("Где договор?")
    await page.clock.install()
    async with page.expect_request("**/api/vera/search"):
        await page.get_by_role("button", name="Спросить", exact=True).click()
    await page.clock.run_for(90000)
    await expect(page.get_by_text("Вера ищет ответ…")).to_be_visible()
    await page.clock.run_for(6000)
    # Поиск ничего не меняет: «могло выполниться» здесь было бы неправдой.
    await expect(page.get_by_text("Нет ответа. Проверьте соединение и обновите данные.")).to_be_visible()
    held.free.set()


@pytest.mark.parametrize(("fault", "reason"), [
    ("lost", "Код раздела не пришёл. Проверьте соединение."), ("build", "Пульт обновился."),
    ("hung", "Сервер не ответил за 30 с."), ("broken", "Ошибка раздела: нет колонки")])
async def test_section_says_why_it_did_not_open(served, chromium, width, fault, reason):
    page, _ = await open_console(chromium, served, width)
    await page.locator("#dock [data-id='office']").wait_for()
    held = Held()

    async def broken(route) -> None:
        await route.fulfill(content_type="text/javascript",
                            body="export function officeJournalView() { throw new Error('нет колонки'); }")

    async def lost(route) -> None:
        await route.abort()

    if fault == "build":
        await page.route(KIT, lambda route: route.fulfill(status=404, body=""))
    if fault == "hung":
        await page.clock.install()
    await page.route(JOURNAL, {"hung": held, "broken": broken}.get(fault, lost))
    await page.evaluate("location.hash = 'office-journal'")
    pane = view(page, "office-journal")
    if fault == "hung":
        await expect(pane.get_by_text("Загрузка…")).to_be_visible()
        await page.clock.run_for(31000)
    await expect(pane.get_by_text("Раздел не загрузился.")).to_be_visible()
    await expect(pane.get_by_role("alert")).to_have_text(reason)
    assert await no_sideways_scroll(page)
    held.free.set()
    await page.unroute(JOURNAL)
    async with page.expect_navigation():
        await pane.get_by_role("button", name="Обновить страницу").click()
    await expect(view(page, "office-journal").get_by_role("heading", name="Журнал работы")).to_be_visible()


async def test_live_view_marks_old_data_until_it_reads_again(served, chromium, width):
    page = await chromium.new_page(viewport={"width": width, "height": browser.WIDTHS[width]})
    await page.goto(f"{served}/console/static/js/view.js")
    await page.evaluate("""async () => {
      const { liveView } = await import("/console/static/js/view.js");
      const root = document.createElement("div");
      document.body.replaceChildren(root);
      window.fail = false;
      window.live = liveView(root, async () => { if (fail) throw new Error("сеть"); return {title: "Карточка"}; },
        data => [Object.assign(document.createElement("h1"), {textContent: data.title})]);
    }""")
    await page.get_by_role("heading", name="Карточка").wait_for()
    assert await page.evaluate("async () => { fail = true; return live.refresh({keepInput: true}); }") is False
    mark = page.locator(".load-stale")
    await expect(mark).to_contain_text(re.compile(r"Данные устарели, прочитаны \d\d\.\d\d, \d\d:\d\d\."))
    await expect(page.get_by_role("heading", name="Карточка")).to_be_visible()
    await page.evaluate("fail = false")
    await mark.get_by_role("button", name="Обновить").click()
    await expect(mark).to_have_count(0)
    await expect(page.get_by_role("heading", name="Карточка")).to_be_visible()


async def test_board_marks_old_cards(served, chromium, width):
    page, _ = await open_console(chromium, served, width, "#tasks")
    board = view(page, "tasks")
    await board.locator("[data-task='T-held']").first.wait_for()
    await page.route(BOARD, lambda route: route.fulfill(status=503, json={"detail": "База занята"}))
    reread = f"async () => (await {STORE}).store.topic('tasks', 'next')"
    await page.evaluate(reread)
    await expect(board.locator(".load-stale")).to_contain_text("Данные устарели, прочитаны")
    await expect(board.locator("[data-task='T-held']").first).to_be_attached()
    assert await no_sideways_scroll(page)
    await page.unroute(BOARD)
    await board.locator(".load-stale").get_by_role("button", name="Обновить").click()
    await expect(board.locator(".load-stale")).to_have_count(0)


async def test_studio_section_marks_old_data(served, chromium, width):
    page, _ = await open_console(chromium, served, width)
    await page.locator("#dock [data-id='team']").wait_for()
    await page.evaluate("location.hash = 'schedule'")
    section = window(page, "team").locator("[data-studio-section='schedule']")
    await section.wait_for()
    await page.evaluate("document.activeElement?.blur()")
    await page.context.route("**/api/studio/team", lambda route: route.fulfill(status=503, json={"detail": "Нет связи"}))
    await expect(section.locator(".load-stale")).to_contain_text("Данные устарели, прочитаны", timeout=20000)
    await expect(section.get_by_text("Утренняя планёрка").first).to_be_attached()


async def test_agents_list_does_not_wait_for_a_slow_part(served, chromium, width):
    held = Held()
    page, _ = await open_console(chromium, served, width)
    await page.locator("#dock [data-id='team']").wait_for()
    await page.clock.install()
    await page.route(OVERVIEW, held)
    await page.evaluate(f"async () => (await {STORE}).invalidate()")
    await page.evaluate("location.hash = 'agents-live'")
    screen = window(page, "team").locator(".ag-screen")
    await expect(screen.get_by_role("heading", name="Карта связей")).to_be_visible()
    waiting = screen.locator("[data-key='extras-waiting']")
    await expect(waiting).to_have_text("Загружаем: Офис…")
    await expect(screen.get_by_text("Офис не отвечает", exact=False)).to_have_count(0)
    assert await no_sideways_scroll(page)

    await page.clock.run_for(26000)
    failed = screen.locator("[data-key='extras-failed']")
    await expect(failed).to_contain_text("Не ответили: Офис.")
    await expect(waiting).to_have_count(0)
    assert await no_sideways_scroll(page)
    held.free.set()
    await failed.get_by_role("button", name="Повторить").click()
    await expect(failed).to_have_count(0)


async def test_agents_screen_keeps_the_part_it_already_has(served, chromium, width):
    page, _ = await open_console(chromium, served, width, "#agents-live")
    screen = window(page, "team").locator(".ag-screen")
    await expect(screen.locator("[data-key='extras-waiting']")).to_have_count(0)
    await expect(screen.get_by_role("heading", name="Карта связей")).to_be_visible()
    await page.route("**/api/agents/activity", lambda route: route.fulfill(status=503, json={"detail": "Занято"}))
    await expect(screen.locator("[data-key='extras-failed']")).to_contain_text(
        re.compile(r"журнал взаимодействий \(показано на \d\d\.\d\d, \d\d:\d\d\)"), timeout=20000)
    await expect(screen.get_by_text("Журнал взаимодействий недоступен.")).to_have_count(0)
