"""Пульт на плохой сети: у записи есть срок и честный текст, раздел говорит, почему не открылся, прежние данные помечены."""
from __future__ import annotations

import asyncio
import contextlib
import re

import pytest
import test_console_browser as browser
from playwright.async_api import Error, expect
from sqlalchemy import update
from test_console_browser import no_sideways_scroll, open_console, view, window
from test_console_task_actions_browser import open_card
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room import questions
from vera_shared.room.owner_actions import pause_by_owner

served = browser.served
chromium = browser.chromium
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("width", [375, 1280])]

UNKNOWN = "Ответа нет. Действие могло выполниться, проверьте карточку"
JOURNAL = re.compile(r"/js/views/office-journal\.js(\?|$)")
OVERVIEW = re.compile(r"/console/api/overview(?:[?]|$)")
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


class Late:
    """Сервер выполнил запись сразу, а ответ до экрана не дошёл."""

    def __init__(self, before=None) -> None:
        self.free = asyncio.Event()
        self.done = asyncio.Event()
        self.bodies: list[dict] = []
        self.before = before

    async def __call__(self, route) -> None:
        self.bodies.append(route.request.post_data_json)
        if self.before:
            await self.before.wait()
        answer = await route.fetch()
        self.done.set()
        await self.free.wait()
        with contextlib.suppress(Error):
            await route.fulfill(response=answer)


REASON = "Причина (необязательно)"
LOCKED = "Черновик можно скопировать"


async def test_action_done_without_answer_shows_the_new_buttons(served, chromium, width):
    page, card, _ = await task_card(chromium, served, width)
    late = Late()
    await page.route("**/actions/pause", late)
    await card.get_by_label(REASON).fill("ждём поставщика")
    await card.locator("[data-action='pause']").click()
    await asyncio.wait_for(late.done.wait(), 10)
    await page.clock.run_for(31000)
    resume = card.locator("[data-action='resume']")
    await expect(resume).to_be_enabled()
    await expect(card.get_by_label(REASON)).to_have_value("")
    await expect(card.get_by_label(REASON)).to_be_editable()
    await expect(card.get_by_text(LOCKED)).to_have_count(0)
    await expect(card.get_by_text(UNKNOWN)).to_have_count(0)
    await expect(card.get_by_role("status").filter(has_text="Задача на паузе")).to_be_visible()
    assert len(late.bodies) == 1
    late.free.set()


async def test_action_done_after_the_reread_does_not_lock_the_draft(served, chromium, width):
    page, card, _ = await task_card(chromium, served, width)
    late = Late(before=asyncio.Event())
    await page.route("**/actions/pause", late)
    await card.get_by_label(REASON).fill("ждём поставщика")
    async with page.expect_request("**/actions/pause"):
        await card.locator("[data-action='pause']").click()
    await page.clock.run_for(31000)
    # Запись ещё не выполнена: карточка перечитана, текст и кнопки на месте.
    await expect(card.get_by_text(UNKNOWN)).to_be_visible()
    await expect(card.get_by_label(REASON)).to_have_value("ждём поставщика")
    await expect(card.locator("[data-action='pause']")).to_be_enabled()
    await pause_by_owner(room="main", task_id="T-held", reason="ждём поставщика")
    await page.evaluate(f"async () => {{ const {{store, invalidate}} = await {STORE}; invalidate(); store.topic('tasks', 'next'); }}")
    await page.clock.run_for(5000)
    await expect(card.locator("[data-action='resume']")).to_be_enabled()
    await expect(card.get_by_label(REASON)).to_have_value("")
    await expect(card.get_by_text(LOCKED)).to_have_count(0)
    late.before.set()
    late.free.set()


async def test_answer_done_without_answer_closes_the_question(served, chromium, width):
    page, _, card, _ = await open_card(chromium, served, "T-held")
    await page.keyboard.press("Escape")  # меню закрыто, вопрос не перекрыт
    await page.set_viewport_size({"width": width, "height": browser.WIDTHS[width]})
    await page.clock.install()
    late = Late()
    await page.route("**/answer", late)
    ask = card.locator(".ask")
    await ask.get_by_label("Ответ", exact=True).fill("Да, берём")
    await ask.get_by_role("button", name="Ответить").click()
    await asyncio.wait_for(late.done.wait(), 10)
    await page.clock.run_for(31000)
    await expect(ask).to_have_count(0)
    await expect(card.locator(".story-text").filter(has_text="Да, берём").first).to_be_attached()
    await expect(card.get_by_text(UNKNOWN)).to_have_count(0)
    late.free.set()


async def test_answer_from_the_summary_done_without_answer(served, chromium, width):
    page, _ = await open_console(chromium, served, width)
    ask = view(page, "summary").locator(".ask")
    await ask.get_by_label("Ответ", exact=True).fill("Да, берём")
    await page.clock.install()
    late = Late()
    await page.route("**/answer", late)
    await ask.get_by_role("button", name="Ответить").click()
    await asyncio.wait_for(late.done.wait(), 10)
    await page.clock.run_for(31000)
    await expect(ask).to_have_count(0)
    late.free.set()


async def test_note_done_without_answer_leaves_no_draft(served, chromium, width):
    page, card, _ = await task_card(chromium, served, width)
    late = Late()
    await page.route("**/notes", late)
    await card.get_by_text("Написать", exact=True).click()
    await card.get_by_label("Комментарий", exact=True).fill("Проверить на телефоне")
    await card.get_by_role("button", name="Отправить").click()
    await asyncio.wait_for(late.done.wait(), 10)
    await page.clock.run_for(31000)
    await expect(card.locator(".comment-text").filter(has_text="Проверить на телефоне")).to_be_attached()
    await expect(card.get_by_label("Комментарий", exact=True)).to_have_value("")
    await expect(card.get_by_text(UNKNOWN)).to_have_count(0)
    late.free.set()


async def test_answer_not_done_keeps_the_text(served, chromium, width):
    page, _, card, _ = await open_card(chromium, served, "T-held")
    await page.keyboard.press("Escape")  # меню закрыто, вопрос не перекрыт
    await page.set_viewport_size({"width": width, "height": browser.WIDTHS[width]})
    await page.route("**/answer", lambda route: route.abort())
    ask = card.locator(".ask")
    async with page.expect_response(re.compile(r"/api/tasks/main/T-held$")):
        await ask.get_by_label("Ответ", exact=True).fill("Да, берём")
        await ask.get_by_role("button", name="Ответить").click()
    await expect(ask.get_by_text(UNKNOWN)).to_be_visible()
    await expect(ask.get_by_label("Ответ", exact=True)).to_have_value("Да, берём")
    await expect(ask.get_by_role("button", name="Ответить")).to_be_enabled()


async def reread(page) -> None:
    """Живое обновление: другая запись изменила задачу."""
    await page.evaluate(f"async () => {{ const {{store, invalidate}} = await {STORE}; invalidate(); "
                        f"(await import(new URL('visible.js', document.querySelector('script[type=module][src]').src))).wakeShown('tasks'); "
                        "await store.topic('tasks', String(Math.random())); }")


async def answer_from_elsewhere() -> None:
    asked = [q for q in await questions.questions_of("main", "T-held") if q["status"] == "open"]
    await questions.answer(room="main", task_id="T-held", qid=asked[0]["qid"], text="Нет, не берём")


async def draft_kept(block, label: str, text: str) -> None:
    field = block.get_by_label(label, exact=True)
    await expect(block.get_by_text(LOCKED)).to_be_visible()
    await expect(field).to_have_value(text)
    await expect(field).not_to_be_editable()
    await expect(block.get_by_text(UNKNOWN)).to_have_count(0)


@pytest.mark.parametrize("place", ["card", "summary"])
async def test_answer_not_done_and_closed_by_another_keeps_the_text(served, chromium, width, place):
    if place == "card":
        page, _, screen, _ = await open_card(chromium, served, "T-held")
        await page.keyboard.press("Escape")  # меню закрыто, вопрос не перекрыт
        await page.set_viewport_size({"width": width, "height": browser.WIDTHS[width]})
    else:
        page, _ = await open_console(chromium, served, width)
        screen = view(page, "summary")
    await page.route("**/answer", lambda route: route.abort())
    ask = screen.locator(".ask")
    await ask.get_by_label("Ответ", exact=True).fill("Да, берём")
    await ask.get_by_role("button", name="Ответить").click()
    await expect(ask.get_by_text(UNKNOWN)).to_be_visible()
    await answer_from_elsewhere()
    await reread(page)
    await draft_kept(ask, "Ответ", "Да, берём")
    await expect(ask.get_by_role("button", name="Ответить")).to_be_disabled()
    assert await no_sideways_scroll(page)


async def test_summary_stops_reading_the_closed_question(served, chromium, width):
    page, _ = await open_console(chromium, served, width)
    ask = view(page, "summary").locator(".ask")
    await page.route("**/answer", lambda route: route.abort())
    await ask.get_by_label("Ответ", exact=True).fill("Да, берём")
    await page.clock.install()
    await ask.get_by_role("button", name="Ответить").click()
    await expect(ask.get_by_text(UNKNOWN)).to_be_visible()
    await answer_from_elsewhere()
    await reread(page)
    await draft_kept(ask, "Ответ", "Да, берём")
    await page.clock.run_for(121000)  # позже сервер ответ уже не запишет
    await reread(page)
    await page.wait_for_load_state("networkidle")
    read: list[str] = []
    page.on("request", lambda request: read.append(request.url))
    async with page.expect_response(BOARD):
        await reread(page)
    await page.wait_for_load_state("networkidle")
    assert [url for url in read if "/api/tasks/main/T-held" in url] == []
    await draft_kept(ask, "Ответ", "Да, берём")


@pytest.mark.parametrize("done", [True, False])
async def test_question_close_without_answer(served, chromium, width, done):
    async with get_session() as s:  # снять вопрос можно, когда исполнителя нет
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == "T-held").values(lease_holder=None, lease_until=None))
    page, _, card, _ = await open_card(chromium, served, "T-held")
    await page.keyboard.press("Escape")  # меню закрыто, вопрос не перекрыт
    await page.set_viewport_size({"width": width, "height": browser.WIDTHS[width]})

    async def lost(route) -> None:
        if done:
            await route.fetch()
        await route.abort()

    await page.route("**/close-question", lost)
    ask = card.locator(".ask")
    await ask.get_by_text("Вопрос больше не актуален", exact=True).click()
    await ask.get_by_label("Причина", exact=True).fill("Уже решили сами")
    await ask.get_by_role("button", name="Снять вопрос").click()
    if done:
        await expect(ask).to_have_count(0)
        await expect(card.locator(".story-text").filter(has_text="Уже решили сами")).to_be_attached()
        return
    await expect(ask.get_by_text(UNKNOWN)).to_be_visible()
    await answer_from_elsewhere()
    await reread(page)
    await draft_kept(ask, "Причина", "Уже решили сами")


@pytest.mark.parametrize("done", [True, False])
async def test_snooze_without_answer_and_another_change(served, chromium, width, done):
    page, card, _ = await task_card(chromium, served, width)

    async def lost(route) -> None:
        if done:
            await route.fetch()
        await route.abort()

    await page.route("**/actions/snooze", lost)
    await card.get_by_label(REASON).fill("ждём поставщика")
    await card.locator("[data-action='snooze']").click()
    if done:
        await expect(card.get_by_role("status").filter(has_text="Задача отложена")).to_be_visible()
        await expect(card.get_by_label(REASON)).to_have_value("")
        await expect(card.get_by_text(UNKNOWN)).to_have_count(0)
        return
    await expect(card.get_by_text(UNKNOWN)).to_be_visible()
    await pause_by_owner(room="main", task_id="T-held", reason="другое устройство")
    await reread(page)
    await draft_kept(card, REASON, "ждём поставщика")
    await expect(card.get_by_role("status").filter(has_text="Задача отложена")).to_have_count(0)


async def test_change_before_the_deadline_keeps_its_message(served, chromium, width):
    page, _, card, _ = await open_card(chromium, served, "T-held")
    await page.keyboard.press("Escape")  # меню закрыто, вопрос не перекрыт
    await page.set_viewport_size({"width": width, "height": browser.WIDTHS[width]})
    await page.clock.install()
    held = Held()
    await page.route("**/answer", held)
    ask = card.locator(".ask")
    await ask.get_by_label("Ответ", exact=True).fill("Да, берём")
    async with page.expect_request("**/answer"):
        await ask.get_by_role("button", name="Ответить").click()
    await answer_from_elsewhere()
    await reread(page)
    await draft_kept(ask, "Ответ", "Да, берём")
    await page.clock.run_for(31000)
    await page.wait_for_load_state("networkidle")
    await draft_kept(ask, "Ответ", "Да, берём")


async def test_snooze_repeated_by_hand_keeps_its_key(served, chromium, width):
    page, card, _ = await task_card(chromium, served, width)
    keys: list[str] = []

    async def lost(route) -> None:
        keys.append(route.request.post_data_json["request_id"])
        await route.abort()

    await page.route("**/actions/snooze", lost)
    snooze = card.locator("[data-action='snooze']")
    for _ in range(2):
        async with page.expect_response(re.compile(r"/api/tasks/main/T-held$")):
            await snooze.click()
        await expect(card.get_by_text(UNKNOWN)).to_be_visible()
        await expect(snooze).to_be_enabled()
    assert len(keys) == 2 and keys[0] == keys[1]


async def test_write_outside_a_card_does_not_mention_it(served, chromium, width):
    page = await chromium.new_page(viewport={"width": width, "height": browser.WIDTHS[width]})
    await page.goto(f"{served}/console/static/js/api.js")
    await page.route("**/console/static/js/api/**", lambda route: route.abort())
    said = await page.evaluate("""async () => {
      const { api } = await import("/console/static/js/api.js");
      const why = (write) => write.then(() => "", (error) => error.message);
      return [await why(api.setDispatcherMode("live")), await why(api.answer("main", "T", 1, "да"))];
    }""")
    assert said == ["Ответа нет. Действие могло выполниться, обновите данные", UNKNOWN]


async def test_project_save_waits_for_the_studio_lock(served, chromium, width):
    page = await chromium.new_page(viewport={"width": width, "height": browser.WIDTHS[width]})
    await page.goto(f"{served}/console/static/js/api.js")
    await page.clock.install()
    held = Held()
    await page.route("**/office-projects/**", held)
    await page.evaluate("""async () => {
      const { api } = await import("/console/static/js/api.js");
      window.ended = [];
      for (const write of [api.createOfficeProject({}), api.saveOfficeProject("k", "vera", {})])
        write.catch(() => ended.push(1));
    }""")
    await page.clock.run_for(65000)
    assert await page.evaluate("ended.length") == 0
    await page.clock.run_for(11000)
    await page.wait_for_function("ended.length === 2")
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
    field = card.get_by_label("Комментарий", exact=True)
    if not await field.is_visible():
        await card.get_by_text("Написать", exact=True).click()
    await field.fill("Проверить на телефоне")
    save = card.get_by_role("button", name="Отправить")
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
    # Часы стоят: идущие сами дошли бы до второго перечитывания экрана (30 с), оно удалось бы раньше клика и убрало кнопку.
    await page.clock.pause_at(await page.evaluate("Date.now() / 1000 + 60"))  # с запасом: под нагрузкой между двумя вызовами проходит больше секунды
    await page.route(OVERVIEW, held)
    await page.evaluate(f"async () => (await {STORE}).invalidate()")
    read: set[str] = set()  # остальное прочитано, пока «Офис» ждёт первого ответа
    page.on("requestfinished", lambda request: read.add(request.url.split("/console/api/")[-1]))
    await page.evaluate("location.hash = 'agents-live'")
    screen = window(page, "team").locator(".ag-screen")
    await expect(screen.get_by_role("heading", name="Работа агентов", exact=True)).to_be_visible()
    await expect(screen.locator(".ag-directory .ag-found[data-kind=coordinator]")).to_be_visible()
    waiting = screen.locator("[data-key='extras-waiting']")
    await expect(waiting).to_have_text("Загружаем: Офис…")
    top = "document.querySelector('.ag-screen [data-key=extras]').nextElementSibling.getBoundingClientRect().top"
    before = await page.evaluate(top)
    await expect(screen.get_by_text("Офис не отвечает", exact=False)).to_have_count(0)
    assert await no_sideways_scroll(page)

    async with asyncio.timeout(20):
        while not read >= {"agents", "agents/roles", "agents/activity", "finance/financier", "studio/settings"}:
            await asyncio.sleep(0.05)
    await expect(waiting).to_have_text("Загружаем: Офис…")
    await page.clock.run_for(26000)
    failed = screen.locator("[data-key='extras-failed']")
    await expect(failed).to_contain_text("Не ответили: Офис.")
    await expect(waiting).to_have_count(0)
    assert await page.evaluate(top) == before
    assert await no_sideways_scroll(page)
    async with page.expect_request(OVERVIEW):
        await failed.get_by_role("button", name="Повторить").click()
    held.free.set()
    await expect(failed).to_have_count(0)
    assert await page.evaluate(top) == before


async def test_agents_screen_keeps_the_part_it_already_has(served, chromium, width):
    page, _ = await open_console(chromium, served, width)
    await page.clock.install()
    event = {"id": "saved-event", "at": "2026-12-20T03:19:50", "source": {"agent": "vera"},
             "target": {"agent": "dispatcher"}, "label": "Подтверждённая передача"}
    await page.route("**/api/agents/activity", lambda route: route.fulfill(json={"items": [event], "broker": []}))
    await page.evaluate("location.hash='agents-live'")
    screen = window(page, "team").locator(".ag-screen")
    await screen.locator(".ag-directory .ag-found[data-kind=coordinator]").click()
    receipt = screen.locator(".am-panel .am-history li")
    await expect(receipt).to_contain_text(event["label"])
    await expect(screen.locator("[data-key='extras-waiting']")).to_have_count(0)
    await expect(screen.get_by_role("heading", name="Работа агентов", exact=True)).to_be_visible()
    await page.route("**/api/agents/activity", lambda route: route.fulfill(status=503, json={"detail": "Занято"}))
    await page.clock.fast_forward(61000)
    await expect(screen.locator("[data-key='extras-failed']")).to_contain_text(
        re.compile(r"журнал взаимодействий \(показано на \d\d\.\d\d, \d\d:\d\d\)"), timeout=20000)
    await expect(screen.get_by_text("Журнал взаимодействий недоступен.")).to_have_count(0)
    await expect(receipt).to_contain_text(event["label"])
