"""Synthetic proposal and two-stage handoff use their existing decision APIs."""
from copy import deepcopy

import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_inbox_proposal_and_two_stage_handoff(served, chromium, width):
    team = deepcopy(browser.STUDIO["team"])
    team["agents"].append({**deepcopy(team["agents"][0]), "agent_def_id": "iris", "name": "Ирис"})
    team["agents"][0]["policy"]["peers"] = ["iris"]
    run = {"id": "synthetic", "title": "Проверка передачи", "plan": "two-stage", "state": "review",
           "at": "2026-12-30T00:00:00", "revision": 1, "index": 0, "jobs": [71], "events": [],
           "steps": [{"agent": "atlas", "prompt": "Первый этап", "review": True},
                     {"agent": "iris", "prompt": "Второй этап", "review": False}]}
    team["runs"] = [run]
    proposal = {"id": "synthetic", "key": "policy:atlas", "label": "Проверка правил", "status": "pending",
                "before": "Старое правило", "after": "Новое правило", "reason": "Проверка",
                "created_at": "2026-12-30T00:00:00", "evidence": []}
    pending = [proposal]
    writes = []
    page, errors = await browser.open_console(chromium, served, width)

    async def proposals(route):
        if route.request.method == "GET":
            await route.fulfill(json={"items": pending})
        else:
            writes.append(route.request.post_data_json)
            pending.clear()
            await route.fulfill(json={"status": "accepted"})

    async def running(route):
        if route.request.method == "POST":
            writes.append(route.request.post_data_json)
            run.update(state="running", index=1, events=[
                {"at": "2026-12-30T00:01:00", "index": 0, "message": "Передача подтверждена"}])
        await route.fulfill(json=run)

    try:
        await page.route("**/console/api/studio/team", lambda route: route.fulfill(json=team))
        await page.route("**/console/api/studio/runs/synthetic", running)
        await page.route("**/console/api/studio/jobs/71", lambda route: route.fulfill(json={"text": "Результат первого этапа", "status": "done"}))
        await page.route("**/console/api/prompt-proposals**", proposals)
        await page.evaluate("location.hash='inbox'")
        inbox = browser.view(page, "inbox")
        await inbox.locator('[data-view="prompt-proposals"] > details > summary').click()
        await expect(inbox.get_by_text("Проверка правил", exact=True)).to_be_visible()
        await inbox.get_by_role("button", name="Принять", exact=True).click()
        await expect(inbox.locator(".pp-count")).to_have_text("0")
        await inbox.get_by_role("link", name="Подтвердить передачу · Проверка передачи · этап 1").click()
        dialog = page.get_by_role("dialog", name="Проверка передачи", exact=True)
        await expect(dialog.get_by_text("Результат первого этапа", exact=True)).to_be_visible()
        await dialog.get_by_role("button", name="Подтвердить передачу", exact=True).click()
        await expect(dialog.get_by_text("Передача подтверждена", exact=True)).to_be_visible()
        assert writes == [{"action": "accept"}, {"index": 0, "action": "continue"}]
        assert not errors
    finally:
        await page.context.close()


async def test_old_proposal_links_select_the_exact_pending_decision(served, chromium):
    pending = [{"id": ident, "key": "policy:atlas", "label": ident, "status": "pending",
                "before": "Старое", "after": "Новое", "reason": "Проверка",
                "created_at": "2026-12-30T00:00:00", "evidence": []} for ident in ("first", "second")]
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        await page.route("**/console/api/prompt-proposals", lambda route: route.fulfill(json={"items": pending}))
        await page.evaluate("location.hash='prompt-proposals:second'")
        view = page.locator('[data-view="prompt-proposals"]')
        picker = view.get_by_label("Выбрать предложение")
        await expect(picker).to_have_value("second")
        await page.evaluate("location.hash='prompt-proposals'")
        await expect(picker).to_have_value("first")
        pending.clear()
        await view.get_by_role("button", name="Обновить", exact=True).click()
        await expect(view).to_contain_text("Нет предложений на проверку")
        await page.evaluate("location.hash='prompt-proposals:second'")
        await expect(view).to_contain_text("Это предложение уже решено или недоступно")
        await expect(view.get_by_role("button", name="Принять", exact=True)).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()
