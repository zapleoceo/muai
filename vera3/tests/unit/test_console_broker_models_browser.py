"""The owner adds, checks and switches models on a phone and a desktop."""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio
ABILITIES = {"text": True, "vision": False, "tools": True, "embeddings": False,
             "context_tokens": None}


def model(name, **extra):
    return {"id": name, "provider": name.split("/")[0], "enabled": True,
            "price": {"kind": "unknown", "known": False}, "abilities": ABILITIES,
            "can_probe": True,
            "probe": {"status": "never", "reason": None, "at": None}, **extra}


@pytest.mark.parametrize("width", [375, 1280])
async def test_owner_manages_models(served, chromium, sqlite_db, width):
    page, errors = await shared.open_console(chromium, served, width, "#broker-models")
    old = model("gemini/fixture-old")
    gone = model("codex-sub/fixture-gone", offered=False)
    fresh = model("codex-sub/fixture-fresh", offered=True, source="account", enabled=False)
    queued = model("codex-sub/fixture-sub", enabled=False,
                   price={"kind": "subscription", "known": True})
    listed = model("opencode-sub/fixture-listed", can_probe=False, price={"kind": "subscription", "known": True})
    models = [old, queued, gone, fresh, listed]
    providers = [{"name": "gemini", "kind": "builtin", "base_url": None},
                 {"name": "codex-sub", "kind": "subscription", "base_url": None}]
    writes, reads_after_probe = [], []

    async def data(route):
        path = urlsplit(route.request.url).path.split("/api/studio/broker/")[1]
        if path == "overview":
            return await route.fulfill(json={
                "series": [{"ts": "2026-12-23T09:00:00Z"}, {"ts": "2026-12-23T10:00:00Z"}],
                "activity": {"models": [
                    {"name": "gemini/fixture-old", "calls": [3, 5], "errors": [0, 1]},
                    {"name": "other/fixture-listed", "calls": [0, 7], "errors": [0, 0]},
                ]}})
        if path == "providers":
            keys = [{"id": 3, "label": "Fixture key", "is_active": True}]
            return await route.fulfill(json={
                "providers": [{"provider": "gemini", "keys": keys}]})
        if route.request.method == "GET":
            if reads_after_probe:
                reads_after_probe.append(1)
                if len(reads_after_probe) > 2:
                    queued["probe"] = {"status": "ok", "reason": None,
                                       "at": "2026-12-23T10:00:00Z"}
            return await route.fulfill(json={"models": models, "providers": providers})
        body = route.request.post_data_json
        writes.append((path, body))
        if path == "models/probe":
            queued["probe"] = {"status": "queued", "reason": None, "at": None}
            reads_after_probe.append(1)
            return await route.fulfill(json=queued)
        if path == "models":
            added = model("gemini/fixture-new", enabled=False, probe={
                "status": "failed", "reason": "no working key for gemini",
                "at": "2026-12-23T10:00:00Z"})
            models.append(added)
            return await route.fulfill(json=added)
        if path == "models/edit":
            return await route.fulfill(status=409, json={"detail": "Отказ Брокера"})
        return await route.fulfill(json={"name": "fixture"})

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    page.set_default_timeout(15000)
    first = page.get_by_role("row", name="gemini/fixture-old")
    await first.get_by_text("цена неизвестна").wait_for()
    await first.get_by_text("Инструменты", exact=True).wait_for()
    switch = first.get_by_role("checkbox")
    await switch.click()
    await first.get_by_text("Отказ Брокера").wait_for()
    assert await switch.is_checked()

    await page.get_by_role("row", name="codex-sub/fixture-gone").get_by_text(
        "Для новых назначений недоступна").wait_for()
    await page.get_by_role("row", name="codex-sub/fixture-fresh").get_by_text(
        "её нужно проверить").wait_for()
    assert await page.get_by_text("Аккаунт сейчас не предлагает").count() == 1

    assert await page.get_by_role("table", name="Мои модели").locator("tbody tr").count() == len(models)
    graph = first.get_by_role("img", name="Всего 8 · ошибок 1")
    await graph.wait_for()
    assert await graph.locator("g").count() == 2
    assert "10:00 UTC" in await graph.locator("title").last.text_content()
    card = page.get_by_role("row", name="opencode-sub/fixture-listed")
    await card.get_by_text("Нет записей").wait_for()
    await card.get_by_text("Из списка подписки").wait_for()
    assert await card.get_by_role("button", name="Проверить").count() == 0

    second = page.get_by_role("row", name="codex-sub/fixture-sub")
    await second.get_by_role("button", name="Проверить").click()
    await second.get_by_text("Идёт проверка").wait_for()
    await second.get_by_text("Проверка пройдена").wait_for()

    await page.get_by_role("button", name="Добавить модель").click()
    dialog = page.get_by_role("dialog")
    await dialog.get_by_label("Название модели").fill("fixture-new")
    await dialog.get_by_role("button", name="Добавить и проверить").click()
    await dialog.get_by_text("Нет рабочего ключа").wait_for()
    assert writes[-1][1]["provider"] == "gemini"
    assert writes[-1][1]["price"] is None
    await dialog.get_by_role("button", name="Закрыть карточку").click()

    await page.get_by_role("button", name="Добавить провайдера").click()
    await dialog.get_by_text("ключ будет отправляться на этот адрес").wait_for()
    await dialog.get_by_label("Название").fill("fixture")
    await dialog.get_by_label("Адрес (https)").fill("https://llm.example.com/v1")
    await dialog.get_by_label("Сохранённый ключ").select_option(
        label="Fixture key · gemini")
    await dialog.get_by_label("Я доверяю этому адресу").check()
    await dialog.get_by_role("button", name="Сохранить провайдера").click()
    await page.get_by_text("Провайдер сохранён").wait_for()
    assert writes[-1] == ("models/providers/fixture",
                          {"base_url": "https://llm.example.com/v1", "key_id": 3})

    assert await page.locator(".bmm").evaluate(
        "e => e.scrollWidth <= e.clientWidth + 1")
    await shared.shot(page, f"broker-models-{width}")
    assert [e for e in errors if "409" not in e] == []
    await page.context.close()
