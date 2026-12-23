"""Clear chain names and the models a subscription account reports, on a phone and a desktop."""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio

NAMES = {
    "agent.office": "Диспетчер", "agent.office.finance": "Финансист", "agent.office.pm": "PM",
    "agent.office.qa": "ОТК", "agent.memory": "Память Веры", "agent.sniffer": "Сниффер",
    "agent.triage": "Разбор входящих", "chat-fast": "Быстрый чат", "chat-smart": "Умный чат",
    "video.generate": "Генерация видео", "video.recognize": "Распознавание видео",
}
SMOKE = "agent.pult-smoke-20261220"
UNKNOWN = "agent.constructor"


def chain(name, status="active"):
    return {"name": name, "kind": "system" if name.startswith("chat-") else "agent", "editable": True,
            "active_version": 1 if status == "active" else None,
            "versions": [{"version": 1, "status": status, "capability": "chat:smart", "deadline_ms": 38000,
                          "steps": [{"provider": "gemini", "tier": "free", "timeout_ms": 8000}],
                          "max_concurrency": None, "budget_usd_day": None, "data_policy": "personal_ok",
                          "json_required": False, "problems": []}]}


@pytest.mark.parametrize("width", [320, 1280])
async def test_chains_have_names_and_keep_their_keys(served, chromium, sqlite_db, width, monkeypatch):
    monkeypatch.setitem(shared.WIDTHS, 320, 700)
    page, errors = await shared.open_console(chromium, served, width, "#queues")
    chains = [*map(chain, NAMES), chain(UNKNOWN), chain(SMOKE, "draft")]
    methods = set()

    async def data(route):
        methods.add(route.request.method)
        path = urlsplit(route.request.url).path
        await route.fulfill(json=chains if path.endswith("/queues") else
                            {"jobs": 0, "spend_usd": 0, "answered": []})

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    view = page.locator(".bq-wrap").first
    rows = view.locator(".bq-row")
    await rows.first.wait_for()
    shown = {await row.locator(".bq-key").inner_text(): await row.locator("strong").inner_text()
             for row in await rows.all() if await row.locator(".bq-key").count()}
    assert shown == NAMES
    unknown = rows.filter(has_text=UNKNOWN)
    assert await unknown.locator("strong").inner_text() == UNKNOWN
    assert await rows.count() == len(NAMES) + 1
    assert await rows.filter(has_text=SMOKE).count() == 0
    await view.get_by_role("heading", name="Диспетчер", exact=True).wait_for()
    await view.locator(".bq-heading").get_by_text("agent.office", exact=True).wait_for()
    assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    await shared.shot(page, f"broker-chain-names-{width}")

    await view.get_by_role("button", name="Архив · 1").click()
    await rows.filter(has_text=SMOKE).click()
    await view.get_by_role("heading", name=SMOKE, exact=True).wait_for()
    await shared.shot(page, f"broker-chain-archive-{width}")
    assert methods == {"GET"} and not errors
    await page.context.close()


@pytest.mark.parametrize("width", [320, 1280])
async def test_account_shows_its_own_dated_model_list(served, chromium, sqlite_db, width, monkeypatch):
    monkeypatch.setitem(shared.WIDTHS, 320, 700)
    page, errors = await shared.open_console(chromium, served, width, "#broker-subscriptions")
    claude = {"provider": "claude-sub", "account_id": "claude-2", "name": "Fixture Claude", "state": "ok",
              "account_models": {
                  "checked_at": "2026-12-23T13:00:00Z",
                  "models": [{"id": "claude-sub/claude-fixture-5-5", "state": "ready"},
                             {"id": "claude-sub/claude-fixture-5-6", "state": "new"}],
                  "missing": ["claude-sub/claude-fixture-4-9"]}}
    older = {"provider": "codex-sub", "account_id": "owner", "name": "Fixture Codex", "state": "ok"}

    async def data(route):
        listing = urlsplit(route.request.url).path.endswith("/subscriptions")
        await route.fulfill(json={"accounts": [claude, older]} if listing else {})

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    await page.get_by_role("button", name="Fixture Claude", exact=False).click()
    models = page.get_by_role("region", name="Модели аккаунта")
    await models.get_by_text("Проверено", exact=False).wait_for()
    lines = await models.locator(".bam-line").all_inner_texts()
    assert [line.split() for line in lines] == [
        ["Подключены", "claude-fixture-5-5"], ["Нет", "в", "каталоге", "claude-fixture-5-6"],
        "В каталоге, но аккаунт не предлагает claude-fixture-4-9".split()]
    await models.scroll_into_view_if_needed()
    assert await page.locator(".bs-settings").evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    assert "undefined" not in await page.locator(".bs-settings").inner_text()
    await shared.shot(page, f"broker-account-models-{width}")
    await page.get_by_role("button", name="Закрыть настройки").click()
    await page.get_by_role("button", name="Fixture Codex", exact=False).click()
    await page.get_by_text("Аккаунт ещё не сообщил свои модели.").wait_for()
    assert not errors
    await page.context.close()
