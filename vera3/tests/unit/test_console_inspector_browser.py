"""Карточки Пульта сохраняют контекст рабочего окна и историю возврата."""

import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 768, 1280])
async def test_task_and_event_in_one_window(served, chromium, width):
    shared = width == 375  # tokens that another card may hold too are an approximation, not a lower bound
    page, errors = await browser.open_console(chromium, served, width, "#tasks")
    try:
        await page.route("**/api/inbox/42/message", lambda route: route.fulfill(json={
            "source": "Telegram", "at": "2026-01-01T15:00:00Z", "attachments": [], "text": "Проверить договор",
        }))
        app = browser.window(page, "office")
        board = app.locator(".board")
        async def measured(route):
            response = await route.fetch()
            data = await response.json()
            await route.fulfill(json={**data, "task_number": 64677, "performers": ["Acer Demo"],
                                      "work_seconds": 3720, "work_partial": False, "work_paused": 600,
                                      "holding": {"seconds": 7320, "marked": 3720, "waited": 0, "unmarked": 3600, "at_least": True},
                                      "tokens": 0, "tokens_uncertain": shared, "tokens_partial": True})

        await page.route("**/api/tasks/main/T-held", measured)
        trigger = board.locator(".kcard[data-task='T-held']")
        await trigger.press("Enter")
        dialog = app.get_by_role("dialog", name="Задача №64677")
        await dialog.get_by_text("Acer Demo", exact=True).wait_for()
        await dialog.get_by_text("1 ч 2 мин", exact=True).wait_for()
        for name, value in (("Подтверждённая работа", "1 ч 2 мин"), ("Пауза во время прогона", "10 мин, это время входит в работу"), ("Была у исполнителя", "не меньше 2 ч 2 мин"),
                            ("Из них не отмечено", "не меньше 1 ч")):
            shown = await dialog.locator(f"dt:text-is('{name}') + dd").first.inner_text()
            assert shown.replace("\xa0", " ") == value, name
        assert await dialog.locator("dt:has-text(\"Токены по квитанциям\") + dd").inner_text() == ("≈ 0" if shared else "≥ 0")
        draft = dialog.get_by_label("Ответ", exact=True)
        await draft.fill("Согласовать")
        await browser.shot(page, f"inspect-{width}")
        assert await dialog.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        if width == 1280:
            left, right = await app.locator(".frame > .content, .frame > .inspector").evaluate_all(
                "nodes => nodes.map(n => n.getBoundingClientRect())")
            assert left["width"] > 300 and left["right"] <= right["left"]
            expand = dialog.get_by_role("button", name="Развернуть карточку")
            await expand.click()
            assert await board.is_hidden()
            await expand.click()
            assert await board.is_visible()
            await draft.focus()
        else:
            assert await board.is_hidden()
        await page.evaluate("location.hash='event:42'")
        event = app.get_by_role("dialog", name="Сообщение")
        await event.get_by_text("Проверить договор").wait_for()
        assert await event.locator(".return:focus").count() == 1
        assert len(page.context.pages) == 1
        await page.keyboard.press("Escape")
        await page.wait_for_url("**/#task:main:T-held")
        assert await draft.input_value() == "Согласовать"
        assert await draft.evaluate("e => e === document.activeElement")
        await page.keyboard.press("Escape")
        await page.wait_for_url("**/#tasks")
        assert await board.is_visible()
        assert await trigger.evaluate("e => e === document.activeElement")
        assert errors == []
    finally:
        await page.context.close()


async def test_detail_preserves_originating_app(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280, "#hub")
    try:
        vera = browser.window(page, "vera")
        await vera.get_by_role("heading", name="Хаб MCP").wait_for()
        await page.locator("#bar").get_by_role("button", name="Создать").click()
        await page.locator("#popover").get_by_role("button", name="Новая задача").click()
        await vera.get_by_placeholder("Что нужно сделать?").fill("Проверить источник")
        await page.keyboard.press("Escape")
        await page.route("**/api/family", lambda route: route.fulfill(json={
            "people": [], "relations": [], "sources": [
                {"title": "Поручение", "url": f"{served}/#task:main:T-held"},
                {"title": "Архив", "url": "https://example.org/#task:main:T-held"},
            ],
        }))
        await page.evaluate("location.hash='family-tree'")
        await vera.locator(".ft-page").get_by_text("Источники", exact=True).click()
        assert await vera.get_by_role("link", name="Архив").get_attribute("target") == "_blank"
        await vera.get_by_role("link", name="Поручение").click()
        await vera.locator(".inspector").get_by_text("Какой домен?").first.wait_for()
        assert not await browser.window(page, "office").count()
        await page.keyboard.press("Escape")
        await page.wait_for_url("**/#family-tree")
        assert len(page.context.pages) == 1
        assert await vera.get_by_role("link", name="Поручение").is_visible()
        assert errors == []
    finally:
        await page.context.close()


async def test_words_about_recorded_work(served, chromium):
    """Nothing recorded is never a zero, and an estimate is compared only with recorded work."""
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async () => {
          const {estimateFacts, workFacts} = await import('./static/js/views/task-estimate.js');
          const estimate = more => ({history:[], waits:[], closed:false, first_hours:2, remaining_seconds:null, unmarked_seconds:0, ...more});
          const held = {seconds:7200, marked:null, waited:0, unmarked:7200, at_least:false};
          const show = (facts, name) => (facts.find(f => f[0] === name)?.[1] || null)?.replaceAll('\\u00a0', ' ') ?? null;
          const left = more => show(estimateFacts({estimate_hours:2, work_seconds:null, estimate:estimate(more)}), 'Осталось');
          const done = more => show(estimateFacts({estimate:estimate({closed:true}), ...more}), 'Оценка и работа');
          const card = more => ['Подтверждённая работа', 'Была у исполнителя', 'Из них не отмечено']
            .map(name => show(workFacts({work_seconds:null, ...more}), name));
          return {
            left: [left({}), left({unmarked_seconds:7200}), left({remaining_seconds:3600, unmarked_seconds:1200}),
              left({remaining_seconds:3600}), left({remaining_seconds:0})],
            done: [done({work_seconds:null}), done({work_seconds:600, work_partial:true}), done({work_seconds:600})],
            card: [card({holding:held}), card({work_seconds:600, work_partial:true, holding:{...held, unmarked:null, at_least:true}}), card({})],
          };
        }""")
        assert found == {
            "left": ["не сравнить: законченной работы не отмечено", "не сравнить: законченной работы не отмечено, не отмечено 2 ч",
                     "не больше 1 ч, не отмечено 20 мин", "≈ 1 ч", "по оценке время вышло, нужна новая"],
            "done": ["первая оценка 2 ч, работа не отмечена, не сравнить", "первая оценка 2 ч, работа не меньше 10 мин, не сравнить",
                     "первая оценка 2 ч, работа 10 мин"],
            "card": [["не отмечена", "2 ч", "2 ч"], ["не меньше 10 мин", "не меньше 2 ч", "неизвестно сколько"], [None, None, None]],
        }
        assert errors == []
    finally:
        await page.context.close()
