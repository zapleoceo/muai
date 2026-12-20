"""Project lifecycle without writes to the running directory."""

import os
from pathlib import Path

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_live_store_browser import new_page

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [320, 768, 1280])
async def test_preview_is_recipient_bound(chromium, served, width):
    context, page, errors = await new_page(chromium, served, 375)
    await page.set_viewport_size({"width": width, "height": 850})
    page.set_default_timeout(6000)
    projects = []
    transfers = []
    previews = []

    def add(key, label, area):
        projects.append(
            {
                "key": key,
                "label": label,
                "area": area,
                "aliases": [],
                "rules": {key: ""},
                "description": "",
                "can_transfer": True,
            }
        )

    add("team", "Команда", "work")

    async def respond(route):
        data = route.request.post_data_json
        if route.request.url.endswith("/create"):
            add(**data)
            return await route.fulfill(json={"key": data["key"]})
        if route.request.url.endswith("/preview"):
            previews.append(data)
            blockers = (
                ["Выберите получателя"]
                if not data["target"] and data["source"] == "demo"
                else []
            )
            return await route.fulfill(
                json=dict(
                    **data,
                    counts={"tasks": 3 if data["source"] == "demo" else 0},
                    token=str(len(previews)),
                    blockers=blockers,
                )
            )
        transfers.append(data)
        if len(transfers) == 1:
            return await route.fulfill(
                status=409, json={"detail": "Повторите предпросмотр"}
            )
        projects[:] = [p for p in projects if p["key"] != data["source"]]
        await route.fulfill(json=data)
        return None

    await context.route(
        "**/api/office-projects", lambda r: r.fulfill(json={"projects": projects})
    )
    await context.route("**/api/office-projects/*", respond)
    try:
        await page.goto(f"{served}/console/#projects")
        view = browser.view(page, "projects")

        def button(name):
            return view.get_by_role("button", name=name, exact=True)

        await button("Новый проект").click()
        await view.get_by_label("Название").fill("Демо")
        await view.get_by_label("Ключ проекта").fill("123")
        await view.get_by_label("Тип проекта").select_option("personal")
        await button("Создать").click()
        await expect(view.get_by_role("status")).to_contain_text("Проверьте")
        await view.get_by_label("Ключ проекта").fill("demo")
        await button("Создать").click()
        await expect(view.locator(".pr-head h2")).to_have_text("Демо")
        await view.get_by_label("Описание").fill("Черновик")
        await expect(button("Удалить проект…")).to_be_disabled()
        await button("Отменить").click()
        await button("Удалить проект…").click()
        await button("Предпросмотр").click()
        await expect(view.get_by_role("alert")).to_have_text("Выберите получателя")
        target = view.get_by_label("Передать в проект")
        await target.select_option("team")
        await button("Предпросмотр").click()
        await expect(view.locator(".pr-preview dd")).to_have_text("3")
        commit = button("Объединить и удалить")
        await expect(commit).to_be_disabled()
        await view.get_by_role("checkbox").check()
        await target.select_option("")
        await expect(commit).to_have_count(0)
        assert not transfers
        await target.select_option("team")
        await button("Предпросмотр").click()
        await view.get_by_role("checkbox").check()
        if folder := os.environ.get("OFFICE_SHOTS"):
            path = Path(folder)
            path.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=path / f"preview-{width}.png")
        assert await browser.no_sideways_scroll(page)
        await commit.click()
        await expect(view.get_by_role("status")).to_have_text("Повторите предпросмотр")
        await expect(commit).to_have_count(0)
        await button("Предпросмотр").click()
        await view.get_by_role("checkbox").check()
        await commit.click()
        await expect(view.locator(".pr-head h2")).to_have_text("Команда")
        assert transfers == [
            {"source": "demo", "target": "team", "token": t} for t in ("3", "4")
        ]
        await button("Удалить проект…").click()
        await button("Предпросмотр").click()
        await view.get_by_role("checkbox").check()
        await button("Удалить проект").click()
        await expect(view.get_by_text("Проект удалён")).to_be_visible()
        assert transfers[-1]["target"] is None
        assert not errors
    finally:
        await context.close()
