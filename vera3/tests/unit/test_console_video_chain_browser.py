"""Isolated Broker catalogue and save requests only. No video jobs."""
import asyncio
import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_console_broker_queues_browser import (
    SAVE,
    SAVED,
    assert_save,
    model_option,
    version,
)

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
async def test_video_chain_steps_and_status_isolation(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    first = {"provider": "gemini", "model": "gemini/gemini-omni-1.2-flash", "tier": "paid", "timeout_ms": 420000}
    second = {**first, "provider": "vivix", "model": "vivix/vivix-w1"}
    video = {"name": "video.generate", "kind": "request_type", "active_version": 1,
             "versions": [version(1, "active", capability="video", steps=[first], deadline_ms=420000)]}
    chat = {"name": "chat-smart", "kind": "system", "editable": True, "active_version": 1,
            "versions": [version(1, "active", capability="chat:smart")]}
    data = {"capabilities": ["video"], "output_modalities": ["video"], "video_queue_eligible": True}
    models = [{**data, "id": first["model"], "owned_by": "gemini", "video_queue_active": True},
              {**data, "id": second["model"], "owned_by": "vivix", "video_queue_active": False, "available": False},
              {**data, "id": "vivix/chat", "owned_by": "vivix", "output_modalities": ["text"]},
              {**data, "id": "gemini/blocked", "owned_by": "gemini", "video_queue_eligible": False,
               "price": {"input_usd_per_mtok": 1, "output_usd_per_mtok": 3}}]
    writes = []
    pending, release = asyncio.Event(), asyncio.Event()

    async def broker(route):
        path = route.request.url.split("/api/studio/")[1]
        if route.request.method == "POST":
            writes.append(path)
        if path == "broker/queues":
            await route.fulfill(json=[chat, video])
        elif path.endswith("/stats"):
            await route.fulfill(json={"jobs": 0, "spend_usd": 0, "answered": []})
        elif path == "models":
            await route.fulfill(json=models)
        elif path == "broker/queues/chat-smart/save":
            if len(writes) == 2:
                pending.set()
                await release.wait()
            await route.fulfill(status=422, json={"detail": "Ошибка chat-smart"})
        elif path == "broker/queues/video.generate/save":
            body = route.request.post_data_json
            assert_save(body, 1, capability="video", steps=[second, first], deadline_ms=840000)
            saved = version(2, "active", capability="video", steps=body["steps"], deadline_ms=840000)
            await route.fulfill(json={**video, "active_version": 2, "versions": [saved]})
        else:
            await route.fulfill(status=404, json={})

    try:
        await page.route(re.compile("/console/api/studio/"), broker)
        await page.evaluate("location.hash='queues'")
        view = page.locator(".bq-wrap").first
        status = view.locator(".bq-status")
        save = view.get_by_role("button", name=SAVE)
        select_video = view.locator(".bq-row", has_text="Генерация видео")
        await save.click()
        await expect(status).to_have_text("Ошибка chat-smart")
        await select_video.click()
        await expect(status).to_be_empty()
        await view.locator(".bq-row", has_text="Сложные запросы").click()
        async with page.expect_response("**/chat-smart/save"):
            await save.click()
            await asyncio.wait_for(pending.wait(), 5)
            await select_video.click()
            release.set()
        add = view.get_by_role("button", name="Добавить шаг")
        await add.click()
        picker = view.get_by_label("Модель шага 2")
        await expect(picker.locator("optgroup option")).to_have_count(2)
        await picker.select_option(model_option(first))
        await save.click()
        await expect(status).to_contain_text("разные видеомодели")
        await picker.select_option(model_option(second))
        await view.locator(".bq-grip").last.press("ArrowUp")
        await expect(view.locator(".bq-video-state").first).to_contain_text("пока не активирован")
        await view.get_by_text("Параметры", exact=True).click()
        deadline = view.get_by_label("Дедлайн, с")
        await expect(deadline).to_have_value("840")
        await deadline.fill("600")
        await save.click()
        await expect(status).to_contain_text("Сумма таймаутов")
        await deadline.fill("840")
        await save.click()
        await expect(status).to_have_text(SAVED)
        assert writes == ["broker/queues/chat-smart/save"] * 2 + ["broker/queues/video.generate/save"]
        for width in [1280, 375]:
            await page.set_viewport_size({"width": width, "height": 850})
            await expect(view.locator(".bq-video-state").first).to_be_visible()
            assert await view.locator(".bq-detail").evaluate("el=>el.scrollWidth <= el.clientWidth + 1")
            await browser.shot(page, f"video-chain-{width}")
        for _ in range(4):
            await add.click()
        await expect(add).to_be_disabled()
        await view.get_by_role("button", name="Удалить шаг 6").click()
        await expect(add).to_be_enabled()
        assert all("422" in message for message in errors)
    finally:
        release.set()
        await page.context.close()
