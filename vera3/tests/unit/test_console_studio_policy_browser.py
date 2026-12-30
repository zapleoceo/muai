"""The legacy policy route displays real Studio data and edits only its two policy fields."""
from copy import deepcopy

import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_studio_policy_edit_keeps_grants_and_revision(served, chromium, width):
    team = deepcopy(browser.STUDIO["team"])
    policy = team["agents"][0]["policy"]
    policy.update(rules="Проверяй источники", limit=8)
    team["templates"] = {"agents": [], "plans": []}
    writes = []
    page, errors = await browser.open_console(chromium, served, width, "#policy")

    async def team_route(route):
        await route.fulfill(json=team)

    async def save(route):
        body = route.request.post_data_json
        writes.append(body)
        policy.update(body, rev=body["rev"] + 1)
        await route.fulfill(json=policy)

    try:
        await page.route("**/console/api/studio/team", team_route)
        await page.route("**/console/api/studio/policy/atlas", save)
        await page.reload()
        content = browser.window(page, "team").locator(".content")
        card = content.locator('[data-studio-policy="atlas"]')
        await expect(content.get_by_role("heading", name="Правила работы Studio")).to_be_visible()
        await expect(card.get_by_text("Запросов сегодня: 2 из 8")).to_be_visible()
        await expect(card.get_by_text("Проверяй источники")).to_be_visible()
        assert not writes

        edit = card.get_by_role("button", name="Изменить правила")
        await edit.click()
        dialog = page.get_by_role("dialog", name="Правила · Атлас", exact=True)
        rules = dialog.get_by_label("Инструкции для модели")
        await expect(rules).to_be_focused()
        await expect(rules).to_have_value("Проверяй источники")
        await expect(dialog.get_by_label("Лимит запросов в день")).to_have_value("8")
        # No change must not invalidate existing pinned workflows.
        await dialog.get_by_role("button", name="Сохранить", exact=True).click()
        await expect(dialog).to_be_hidden()
        await expect(edit).to_be_focused()
        assert not writes

        previous = dict(policy)
        await edit.click()
        await rules.fill("Называй источник")
        await dialog.get_by_label("Лимит запросов в день").fill("")
        await dialog.get_by_role("button", name="Сохранить", exact=True).click()
        await expect(card.get_by_text("Называй источник")).to_be_visible()
        await expect(card.get_by_text("Запросов сегодня: 2 · без лимита")).to_be_visible()
        assert writes == [{**previous, "rules": "Называй источник", "limit": None}]
        assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
        assert not errors
    finally:
        await page.context.close()


async def test_studio_policy_conflict_keeps_draft(served, chromium):
    team = deepcopy(browser.STUDIO["team"])
    team["templates"] = {"agents": [], "plans": []}
    writes = []
    page, errors = await browser.open_console(chromium, served, 1280, "#policy")

    async def reject(route):
        writes.append(route.request.post_data_json)
        await route.fulfill(status=409, json={"detail": "Правила изменились. Обновите страницу"})

    try:
        await page.route("**/console/api/studio/team", lambda route: route.fulfill(json=team))
        await page.route("**/console/api/studio/policy/atlas", reject)
        await page.reload()
        content = browser.window(page, "team").locator(".content")
        card = content.locator('[data-studio-policy="atlas"]')
        edit = card.get_by_role("button", name="Изменить правила")
        await edit.click()
        dialog = page.get_by_role("dialog", name="Правила · Атлас", exact=True)
        rules = dialog.get_by_label("Инструкции для модели")
        limit = dialog.get_by_label("Лимит запросов в день")
        await rules.fill("Черновик")
        await limit.fill("9")
        await dialog.get_by_role("button", name="Сохранить", exact=True).click()
        await expect(dialog.get_by_text("Правила изменились. Обновите страницу")).to_be_visible()
        await expect(rules).to_have_value("Черновик")
        await expect(limit).to_have_value("9")
        await rules.press("Escape")
        await expect(dialog).to_be_hidden()
        await expect(edit).to_be_focused()
        assert len(writes) == 1
        assert not [error for error in errors if "409" not in error]
    finally:
        await page.context.close()


@pytest.mark.parametrize(("action", "field", "updated", "value", "submit", "toast"), [
    ("Права и связи", "Должность", "role", "Старший аналитик", "Сохранить правила",
     "Правила сохранены. Проверьте процессы агента."),
    ("Бюджет", "Дневной бюджет запросов", "limit", 12, "Сохранить бюджет", "Бюджет сохранён"),
], ids=["settings", "budget"])
async def test_studio_passport_policy_writes_keep_revision_and_other_fields(
    served, chromium, action, field, updated, value, submit, toast,
):
    team = deepcopy(browser.STUDIO["team"])
    policy = team["agents"][0]["policy"]
    policy.update(rev=7, limit=8, rules="Проверяй источники")
    team["templates"] = {"agents": [], "plans": []}
    expected = {**policy, updated: value}
    policy.update(id="atlas", at="2026-12-01T00:00:00")
    writes = []
    page, errors = await browser.open_console(chromium, served, 1280, "?map=1#department")

    async def save(route):
        writes.append((route.request.method, route.request.post_data_json))
        if len(writes) == 1:
            await route.fulfill(status=409, json={"detail": "Правила изменились. Обновите страницу"})
        else:
            policy.update(route.request.post_data_json, rev=8)
            await route.fulfill(json=policy)

    try:
        await page.route("**/console/api/studio/team", lambda route: route.fulfill(json=team))
        await page.route("**/console/api/studio/policy/atlas", save)
        await page.reload()
        passport = browser.window(page, "team").locator(".inspector")
        await browser.window(page, "team").locator('.content [data-profile="atlas"]').click()
        entry = passport.get_by_role("button", name=action, exact=True)
        await entry.click()
        editor = page.get_by_role("dialog", name=f"{action} · Атлас", exact=True)
        control = editor.get_by_label(field)
        await expect(control).to_be_focused()
        await control.fill(str(value))
        await editor.get_by_role("button", name="Отмена", exact=True).click()
        await expect(entry).to_be_focused()
        assert not writes

        await entry.click()
        await control.fill(str(value))
        await editor.get_by_role("button", name=submit, exact=True).click()
        await expect(editor.get_by_text("Правила изменились. Обновите страницу")).to_be_visible()
        await expect(control).to_have_value(str(value))
        assert writes == [("POST", expected)]

        await editor.get_by_role("button", name=submit, exact=True).click()
        await expect(page.locator("#toast")).to_have_text(toast)
        await expect(passport.get_by_role("heading", name="Паспорт агента")).to_be_visible()
        assert writes == [("POST", expected)] * 2
        assert not [error for error in errors if "409" not in error]
    finally:
        await page.context.close()
