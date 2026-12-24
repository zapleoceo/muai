"""Owner review uses synthetic proposals. No real rule is changed."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
async def test_review_nightly_changes(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    proposal = {
        "key": "triage", "label": "Секретарь · Разбор входящих", "status": "pending",
        "before": "Определи проект.\nДля каждого письма создай задачу.\nСохрани ссылку на источник.",
        "after": "Определи проект.\nДля каждого поручения создай задачу.\nПроверь, нет ли дубликата.\nСохрани ссылку на источник.",
        "reason": "Уведомления о доставке создавали лишние задачи. Предлагается отделить их от поручений.",
        "created_at": "2026-12-21T01:30:00Z", "evidence": ["#task:main:office-review", "#inbox:21", "Пример <b>без разметки</b>"],
    }
    pending = [dict(proposal, id=str(i)) for i in range(4)]
    sent = []

    async def handle(route):
        if route.request.method == "GET":
            await route.fulfill(json={"items": pending})
            return
        choice = route.request.post_data_json
        key = route.request.url.split("/")[-1]
        sent.append([key, choice])
        pending[:] = [p for p in pending if p["id"] != key]
        if key == "3":
            await route.fulfill(status=409, json={"detail": "Конфликт версий"})
        else:
            await route.fulfill(json={"status": "accepted" if choice["action"] == "accept" else "rejected"})

    try:
        await page.route("**/api/prompt-proposals**", handle)
        await page.evaluate("location.hash='prompt-proposals'")
        view = page.locator('[data-view="prompt-proposals"]')
        await expect(view.locator(".pp-changed")).to_have_count(2)
        await expect(view.locator(".pp-diff-head")).to_contain_text("Было−1Стало+2")
        await expect(view.locator("[data-side=after] mark")).to_contain_text("поручени")
        await view.locator(".pp-context summary").click()
        await expect(view.get_by_role("link", name="Входящее №21")).to_have_attribute("href", "#inbox:21")
        await expect(view.locator(".pp-context a")).to_have_count(2)
        await expect(view.locator(".pp-context li").last).to_have_text("Пример <b>без разметки</b>")
        await view.locator(".pp-context summary").click()
        await browser.shot(page, "prompt-proposals-1280")
        await view.get_by_role("button", name="Принять", exact=True).click()
        await expect(view.locator(".pp-count")).to_have_text("3")
        await view.get_by_role("button", name="Отклонить", exact=True).click()
        await expect(view.locator(".pp-count")).to_have_text("2")
        await page.set_viewport_size({"width": 375, "height": 810})
        await expect(view.locator(".pp-row").first.locator(".pp-cell:visible")).to_have_count(1)
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, "prompt-proposals-375")
        edit = view.get_by_role("button", name="Редактировать", exact=True)
        field = view.get_by_label("Новый текст")
        await edit.click()
        apply = view.get_by_role("button", name="Применить правку", exact=True)
        await field.fill("  ")
        await expect(apply).to_be_disabled()
        await field.fill("Пропусти повторное уведомление")
        await expect(view.locator(".pp-diff")).to_contain_text("Пропусти повторное уведомление")
        await apply.click()
        await expect(view.locator(".pp-count")).to_have_text("1")
        await edit.click()
        await field.fill("Мой черновик")
        await apply.click()
        await expect(view.get_by_role("alert")).to_contain_text("Версия изменилась")
        await expect(field).to_have_value("Мой черновик")
        await expect(apply).to_have_count(0)
        await view.get_by_text("Закрыть черновик и обновить").click()
        await expect(view).to_contain_text("Нет предложений на проверку")
        assert sent == [["0", {"action": "accept"}], ["1", {"action": "reject"}],
                        ["2", {"action": "accept", "text": "Пропусти повторное уведомление"}],
                        ["3", {"action": "accept", "text": "Мой черновик"}]]
        assert not [error for error in errors if "409" not in error]
    finally:
        await page.context.close()
