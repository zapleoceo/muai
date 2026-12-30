"""Questions must not displace the queue, including long and grouped requests."""

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_live_store_browser import new_page
from test_console_office_adaptive import check, fixtures

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "width,height", [(320, 680), (375, 812), (768, 1024), (1280, 850)]
)
async def test_question_overview(chromium, served, width, height):
    context, page, errors = await new_page(chromium, served, 375)
    questions = [
        {
            "event_id": str(n),
            "question": "К какому проекту отнести сообщение? Назовите проект разово или укажите постоянное правило.",
            "title": [
                "Запуск нового офиса",
                "Анонс встречи",
                "Договор и сроки поставки",
                "Перенос встречи на следующую неделю и подготовка документов",
            ][min(n // 5, 3)],
            "signal_group": str(n // 5) if n < 15 else None,
            "source": "telegram" if n < 10 else "gmail",
            "can_revisit": n < 15,
        }
        for n in range(30)
    ]
    posted = []

    async def reply(route):
        posted.append(route.request.post_data_json)
        await route.fulfill(
            json={"accepted": True, "revisit_requested": True, "revisiting": 4}
        )

    try:
        await page.set_viewport_size({"width": width, "height": height})
        page.set_default_timeout(7000)
        await fixtures(context, questions)
        await context.route("**/api/prompt-proposals", lambda route: route.fulfill(json={"items": [
            {"id": "one", "key": "policy:atlas", "label": "Правила Атласа", "status": "pending", "before": "Старое",
             "after": "Новое", "reason": "Проверка", "created_at": "2026-12-30T00:00:00", "evidence": []}]}))
        await context.route("**/api/inbox/2/clarification", reply)
        await context.route("**/api/inbox/clarifications/revisit", lambda route: route.fulfill(
            json={"queued": 5, "pending": 2, "skipped": 23}))
        await page.goto(f"{served}/console/#inbox")
        app = browser.window(page, "office")
        summary = app.locator(".inbox-pending > summary")
        await expect(summary.locator(".iq-count")).to_have_text("30")
        await expect(summary.locator(".iq-context")).to_have_text(
            "3 группы · 15 отдельных"
        )
        await expect(app.locator(".inbox-item").first).to_be_in_viewport()
        await expect(app.locator('a[href="#prompt-proposals"]')).to_have_count(0)
        proposals = app.locator('[data-view="prompt-proposals"]')
        await expect(proposals.locator("summary", has_text="Предложения правил")).to_be_visible()
        await expect(proposals.get_by_role("button", name="Принять", exact=True)).to_be_hidden()
        await expect(app.locator(".inbox-item").first).to_be_in_viewport()
        await check(page, width, "overview")
        await summary.click()
        await expect(app.locator(".inbox-questions [data-group]")).to_have_count(3)
        await expect(app.locator(".inbox-questions [data-event]")).to_have_count(30)
        await check(page, width, "groups")
        await app.get_by_role("button", name="Перечитать и распределить").click()
        await expect(app.locator(".iq-reread small")).to_contain_text("отправлено 5 · уже в очереди 2")
        await page.evaluate("location.hash='inbox:2'")
        entry = app.locator('.inbox-questions [data-event="2"]')
        await expect(entry.locator("textarea")).to_be_focused()
        box = entry.get_by_role("checkbox")
        await expect(box).not_to_be_checked()
        await entry.locator("textarea").fill("Проект Офис")
        await box.check()
        await expect(entry.get_by_text("Ответить в Пульте")).to_be_in_viewport()
        await check(page, width, "review")
        await entry.get_by_text("Ответить в Пульте").click()
        await expect(
            page.get_by_text("Ответ сохранён. Повторный разбор похожих вопросов · 4")
        ).to_be_visible()
        assert posted == [{"answer": "Проект Офис", "revisit": True}]
        assert not errors
    finally:
        await context.close()
