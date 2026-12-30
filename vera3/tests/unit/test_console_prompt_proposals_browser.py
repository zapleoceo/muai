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
        await expect(view.locator(".pp-context a")).to_have_count(3)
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


def _effect(days, asked, returned):
    def side(value):
        if value is None:
            return {"before": None, "after": None, "text": "Мало данных: вывода нет"}
        return {"before": value[0], "after": value[1], "text": "До, после"}
    counts = {"cards": 10, "asked": 1, "reviews": 10, "rejected": 1}
    return {"days": days, "project": None, "before": counts, "after": counts,
            "questions": side(asked), "rejections": side(returned)}


def _accepted(ident, label, status="accepted", **extra):
    return {"id": ident, "key": "triage", "label": label, "reason": "Причина",
            "decided_at": "2026-12-20T10:00:00Z", "status": status, **extra}


@pytest.mark.asyncio
@pytest.mark.parametrize("dark", [True, False], ids=["dark", "light"])
@pytest.mark.parametrize("width", [375, 1280])
async def test_accepted_change_shows_before_and_after(served, chromium, width, dark):
    page, errors = await browser.open_console(chromium, served, width)
    await page.evaluate("dark => localStorage.setItem('vera-os.dark', dark)", str(dark).lower())
    await page.reload()
    accepted = [
        _accepted("enough", "Секретарь · <b>Разбор</b>", effect=_effect(7, (0.12, 0.07), (0.09, 0.09))),
        _accepted("early", "Аналитик · Сводка", effect=_effect(2.5, None, (0.1, 0.3))),
        _accepted("no-field", "Без поля"),
        _accepted("broken", "Сломанное поле", effect={"days": 7, "questions": "?", "rejections": None}),
        _accepted("cancelled", "Отменённая", status="reverted", effect=_effect(7, (0.5, 0.1), (0.5, 0.1))),
        _accepted("rejected", "Отклонённая", status="rejected", effect=_effect(7, (0.5, 0.1), (0.5, 0.1))),
        _accepted("pending", "Ждёт решения", status="pending", effect=_effect(7, (0.5, 0.1), (0.5, 0.1))),
    ]

    async def handle(route):
        url = route.request.url
        await route.fulfill(json={"items": accepted if "/accepted" in url else []})

    try:
        await page.route("**/api/prompt-proposals**", handle)
        await page.evaluate("location.hash='inbox'")
        await expect(browser.view(page, "inbox")).to_be_visible()
        await page.evaluate("""async () => {
          const {acceptedHistory}=await import('./static/js/views/prompt-history.js');
          const button=acceptedHistory(['triage']);document.body.append(button);button.click();
        }""")
        view = page.get_by_role("dialog", name="Принятые правки", exact=True)
        rows = view.locator("article")
        await expect(rows).to_have_count(5)
        await expect(rows.nth(0)).to_contain_text(
            "Вопросов вам: было 12%, стало 7%. Возвратов с проверки: было 9%, стало 9%. Сравнение за 7 дней")
        await expect(rows.nth(0).locator("b").first).to_have_text("Секретарь · <b>Разбор</b>")
        await expect(rows.nth(0).locator("b b")).to_have_count(0)
        await expect(rows.nth(1)).to_contain_text("Пока рано судить")
        await expect(view).to_contain_text("Прежний текст возвращён")
        await expect(view).not_to_contain_text("Отклонённая")
        await expect(view).not_to_contain_text("Ждёт решения")
        assert await page.locator("body.dark").count() == int(dark)
        assert await browser.no_sideways_scroll(page)
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_outdated_proposal_is_marked_and_cannot_be_accepted(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    proposal = {"id": "1", "key": "triage", "label": "Секретарь", "status": "pending", "stale": False,
                "before": "Старое", "after": "Новое", "reason": "Причина",
                "created_at": "2026-12-21T01:30:00Z", "evidence": []}
    pending = [proposal, dict(proposal, id="2", label="Аналитик")]
    sent = []

    async def handle(route):
        if route.request.url.endswith("/accepted"):
            await route.fulfill(json={"items": []})
        elif route.request.method == "GET":
            await route.fulfill(json={"items": pending})
        else:
            ident = route.request.url.split("/")[-1]
            sent.append((ident, route.request.post_data_json))
            pending[:] = [item for item in pending if item["id"] != ident]
            await route.fulfill(json={"status": "rejected"})

    try:
        await page.route("**/api/prompt-proposals**", handle)
        await page.evaluate("location.hash='prompt-proposals'")
        view = page.locator('[data-view="prompt-proposals"]')
        picker = view.get_by_label("Выбрать предложение")
        await expect(picker).to_have_value("1")
        await view.get_by_role("button", name="Редактировать", exact=True).click()
        field = view.get_by_label("Новый текст")
        await field.fill("Мой черновик")
        apply = view.get_by_role("button", name="Применить правку", exact=True)
        await expect(apply).to_be_enabled()
        proposal["stale"] = True
        pending.reverse()
        await view.get_by_role("button", name="Обновить", exact=True).click()
        await expect(view.locator(".pp-stale")).to_contain_text("Устарело")
        await expect(picker).to_have_value("1")
        await expect(picker.locator('option[value="1"]')).to_contain_text("устарело")
        await expect(field).to_have_value("Мой черновик")
        await expect(apply).to_be_disabled()
        await apply.dispatch_event("click")
        await view.get_by_role("button", name="Отклонить", exact=True).click()
        await expect(view.locator(".pp-count")).to_have_text("1")
        assert sent == [("1", {"action": "reject"})]
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.asyncio
async def test_queue_does_not_read_accepted_history(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    pending = [{"id": "1", "key": "triage", "label": "Секретарь", "status": "pending", "before": "Старое",
                "after": "Новое", "reason": "Причина", "created_at": "2026-12-21T01:30:00Z", "evidence": []}]

    history = []

    async def handle(route):
        if "/accepted" not in route.request.url:
            await route.fulfill(json={"items": pending})
        else:
            history.append(route.request.url)
            await route.fulfill(status=500, json={"detail": "сбой"})

    try:
        await page.route("**/api/prompt-proposals**", handle)
        await page.evaluate("location.hash='prompt-proposals'")
        view = page.locator('[data-view="prompt-proposals"]')
        await expect(view.locator(".pp-count")).to_have_text("1")
        await expect(view.get_by_role("button", name="Принять", exact=True)).to_be_enabled()
        await expect(view.locator(".pp-notice")).to_have_text("")
        assert history == []
        # Сбой истории виден в её окне и не трогает очередь решений.
        await page.evaluate("""async () => {
          const {acceptedHistory}=await import('./static/js/views/prompt-history.js');
          const button=acceptedHistory(['triage']);document.body.append(button);button.click();
        }""")
        dialog = page.get_by_role("dialog", name="Принятые правки", exact=True)
        await expect(dialog.get_by_role("alert")).to_contain_text("Не удалось загрузить принятые правки")
        await expect(view.locator(".pp-count")).to_have_text("1")
        assert len(history) == 1
        assert not [error for error in errors if "500" not in error]
    finally:
        await page.context.close()
