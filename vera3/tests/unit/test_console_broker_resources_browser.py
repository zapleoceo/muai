"""Exercise owner operations in the broker window with synthetic records."""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest
import test_console_browser as shared

served = shared.served
chromium = shared.chromium
pytestmark = pytest.mark.asyncio

KEY = {"id": 1, "provider": "gemini", "label": "Fixture key", "tier": "free", "scopes": ["llm:chat"],
       "is_active": True, "status": "alive", "daily_used": 7, "daily_cost_used_usd": 0.048,
       "daily_cost_cap_usd": 2, "calls": 24, "errs": 3, "last_used_at": "2026-12-20T10:00:00Z",
       "axes": [{"name": "RPD", "used": 7, "cap": 80, "pct": 9}]}
MODEL = {"id": "gemini/fixture-chat-model", "caps": ["chat"], "routed": True, "rotation": True,
         "price_in": 0.2, "price_out": 1.7, "calls": 312, "success": 97, "p50": 444}
CATALOGUE = [
    {"provider": "gemini", "scopes": ["llm:chat"], "default_scope": "llm:chat"},
    {"provider": "cerebras", "scopes": ["llm:chat"], "default_scope": "llm:chat"},
    {"provider": "vivix", "scopes": ["llm:video"], "default_scope": "llm:video",
     "default_tier": "paid", "routing_status": "credential_only"},
    {"provider": "elevenlabs", "scopes": ["llm:speech"], "default_scope": "llm:speech", "default_tier": "paid"},
]
ACCOUNT = {"provider": "codex-sub", "account_id": "owner", "name": "Fixture Codex", "state": "ok",
           "model_evidence": {"model_id": "codex-sub/gpt-6.1-terra", "kind": "configured_and_completed",
                              "verified_at": "2026-12-20T10:00:00Z"}}
LEGACY_ACCOUNT = {"provider": "claude-sub", "account_id": "owner", "name": "Fixture Claude",
                  "state": "logged_out"}
LOGIN = {"id": 4, "state": "awaiting_user", "wants_code": True, "active": True,
         "auth_url": "https://auth.openai.com/fixture"}
GO_ACCOUNT = {"provider": "opencode-sub", "account_id": "go", "name": "OpenCode Go", "state": "ok"}
GO_QUOTA = {
    "last_success_at": "2026-12-20T10:00:00Z",
    "windows": [
        {"window": "5h", "state": "available", "percent_used": 25, "percent_remaining": 75,
         "resets_at": "2026-12-20T15:00:00Z"},
        {"window": "week", "state": "stale"},
        {"window": "month", "state": "unavailable"},
    ],
    "periods": [
        {"hours": 24, "models": [{"model": "fixture-go", "runs": 1, "calls": 2,
                                  "input_tokens": 0, "output_tokens": None, "cache_write_tokens": 3,
                                  "runs_with_usage": 1}]},
        {"hours": 168, "models": []},
    ],
}


@pytest.mark.parametrize("width", [375, 1280])
async def test_provider_and_subscription_actions(served, chromium, sqlite_db, width):
    page, errors = await shared.open_console(chromium, served, width, "#pool")
    writes = []

    async def data(route):
        path = urlsplit(route.request.url).path.removeprefix("/console/api/studio/broker/")
        posting = route.request.method == "POST"
        if posting:
            writes.append((path, route.request.post_data_json))
        result = {
            "providers": {"providers": [
                {"provider": "gemini", "alive": 1, "total": 1, "keys": [KEY],
                 "models": [MODEL], "calls_1h": 17, "errs_1h": 2},
                {"provider": "cerebras", "alive": 0, "total": 1, "keys": [
                    {"id": 12, "provider": "cerebras", "label": "Retired fixture", "is_active": False},
                ]},
            ], "catalogue": CATALOGUE, "opencode_go": GO_QUOTA},
            "provider-keys/1/test": {"verdict": "alive", "http_status": 200},
            "subscriptions": {"accounts": [ACCOUNT, LEGACY_ACCOUNT]},
            "subscriptions/codex-sub/owner/login": LOGIN if posting else {},
            "subscription-logins/4/code": {"id": 4, "state": "done"},
        }.get(path, {"ok": True})
        await route.fulfill(json=result)

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    page.set_default_timeout(8000)
    await page.get_by_text("Архив провайдеров · 1").wait_for()
    assert await page.get_by_role("region", name="Подписка OpenCode Go").count() == 0
    assert not await page.get_by_text("cerebras", exact=True).is_visible()
    await page.get_by_text("Архив провайдеров · 1").click()
    await page.get_by_text("cerebras", exact=True).wait_for()
    await page.get_by_role("button", name="cerebras", exact=True).click()
    retired = page.get_by_role("table", name="Ключи cerebras", exact=True)
    await retired.get_by_role("button", name="Retired fixture").wait_for()
    await retired.get_by_text("Выключен", exact=True).wait_for()
    await page.get_by_text("Архив провайдеров · 1").click()
    providers = page.get_by_role("table", name="Провайдеры", exact=True)
    await providers.get_by_role("cell", name="17 / 2").wait_for()
    for label in ("Модели", "Бесплатный"):
        assert await providers.get_by_text(label, exact=True).evaluate("""node => {
            const range = document.createRange();
            range.selectNodeContents(node);
            return range.getClientRects().length === 1;
        }""")
    assert await providers.evaluate("e => e.parentElement.scrollWidth <= e.parentElement.clientWidth + 1")
    eleven = providers.get_by_role("button", name="ElevenLabs", exact=True)
    await eleven.wait_for()
    assert await eleven.evaluate("""node => {
        const range = document.createRange();
        range.selectNodeContents([...node.childNodes].find(n => n.nodeType === Node.TEXT_NODE));
        return range.getClientRects().length === 1;
    }""")
    await shared.shot(page, f"broker-providers-{width}")
    await page.get_by_role("checkbox", name="Только с живыми ключами").check()
    assert await providers.get_by_role("row").count() == 2
    await page.get_by_role("checkbox", name="Только с живыми ключами").uncheck()
    await page.get_by_label("Поиск", exact=True).fill("fixture-chat-model")
    assert await providers.get_by_role("row").count() == 2
    await page.get_by_role("button", name="gemini", exact=True).click()
    keys = page.get_by_role("table", name="Ключи gemini", exact=True)
    await keys.get_by_text("24 / 3", exact=True).wait_for()
    await keys.get_by_text("RPD · 7 / 80", exact=True).wait_for()
    await keys.get_by_text("0,048 $ / 2,00 $", exact=True).wait_for()
    await providers.get_by_role("button", name="Модели", exact=True).click()
    models = page.get_by_role("table", name="Модели gemini", exact=True)
    await models.get_by_text("444 мс", exact=True).wait_for()
    await models.get_by_text("97 %", exact=True).wait_for()
    await models.get_by_text("0,20 $ / 1,70 $", exact=True).wait_for()
    await providers.get_by_role("button", name="Ключи", exact=True).click()
    await page.get_by_role("button", name="Fixture key", exact=False).click()
    await page.get_by_role("button", name="Проверить ключ").click()
    await page.get_by_text("Работает · HTTP 200").wait_for()
    await page.get_by_role("button", name="Изменить", exact=True).click()
    await page.get_by_label("Название").fill("Fixture edited key")
    await page.get_by_role("button", name="Сохранить").click()
    await page.get_by_text("Ключ обновлён").wait_for()
    assert writes[-1][0] == "provider-keys/1/edit"
    assert writes[-1][1]["label"] == "Fixture edited key"
    assert "token" not in writes[-1][1]
    await page.get_by_role("button", name="Добавить ключ", exact=True).first.click()
    dialog = page.get_by_role("dialog")
    await dialog.get_by_label("Провайдер").select_option("vivix")
    assert await dialog.get_by_label("Тариф ключа").input_value() == "paid"
    await dialog.get_by_text("Генерация ещё недоступна", exact=False).wait_for()
    await dialog.get_by_label("Провайдер").select_option("elevenlabs")
    assert await dialog.get_by_label("Тариф ключа").input_value() == "paid"
    await dialog.get_by_label("Название").fill("Fixture speech key")
    await dialog.get_by_label("Ключ API").fill("fixture-secret")
    await dialog.get_by_role("button", name="Добавить ключ").click()
    await page.get_by_text("Ключ добавлен").wait_for()
    assert writes[-1][0] == "provider-keys"
    assert writes[-1][1]["provider"] == "elevenlabs"
    assert writes[-1][1]["scopes"] == ["llm:speech"]
    await page.evaluate("location.hash = 'broker-subscriptions'")
    codex = page.get_by_role("button", name="Fixture Codex", exact=False)
    await codex.get_by_text("codex-sub/gpt-6.1-terra · Маршрут проверен", exact=False).wait_for()
    await page.get_by_role("button", name="Fixture Claude", exact=False).get_by_text("Требуется вход").wait_for()
    await codex.click()
    await page.get_by_role("button", name="Войти заново", exact=True).click()
    assert await page.get_by_role("link", name="Открыть страницу входа").get_attribute("href") == LOGIN["auth_url"]
    await page.get_by_label("Адрес из браузера после входа").fill("fixture-code")
    await page.get_by_role("button", name="Передать подтверждение").click()
    await page.get_by_text("Вход выполнен").wait_for()
    assert writes[-1] == ("subscription-logins/4/code", {"code": "fixture-code"})
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [320, 1280])
async def test_opencode_quota_loads_in_its_subscription_drawer(served, chromium, sqlite_db, width, monkeypatch):
    monkeypatch.setitem(shared.WIDTHS, 320, 700)
    page, errors = await shared.open_console(chromium, served, width, "#broker-subscriptions")
    quota_reads = 0
    quota_data = GO_QUOTA
    broker_unreachable = False

    async def data(route):
        nonlocal quota_reads
        path = urlsplit(route.request.url).path.removeprefix("/console/api/studio/broker/")
        if path == "providers":
            quota_reads += 1
            if broker_unreachable:
                await route.fulfill(status=503, json={"detail": "Unavailable"})
                return
        fixture = {**ACCOUNT, "quota_windows": [{"window": "5h", "percent_used": 34},
                                                 {"window": "week", "percent_used": 100}]}
        result = {"subscriptions": {"accounts": [fixture, GO_ACCOUNT]},
                  "providers": {"opencode_go": quota_data}}.get(path, {})
        await route.fulfill(json=result)

    await page.route("**/console/api/studio/broker/**", data)
    await page.clock.install()
    await page.reload()
    page.set_default_timeout(8000)
    settings = page.get_by_role("complementary", name="Настройки подписки")
    quota = settings.get_by_role("region", name="Подписка OpenCode Go")
    mini = page.get_by_role("button", name="Fixture Codex", exact=False)
    await mini.get_by_text("66%", exact=True).wait_for()
    assert await mini.locator(".bs-ring").all_text_contents() == ["66%", "0%"]
    assert await mini.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    await mini.click()
    assert await settings.locator(".bs-ring").all_text_contents() == ["66%", "0%"]
    await settings.get_by_role("button", name="Обновить статус").wait_for()
    assert await quota.count() == 0 and quota_reads == 1
    close = settings.get_by_role("button", name="Закрыть настройки")
    await close.click()
    await page.get_by_role("button", name="OpenCode Go", exact=False).click()
    await quota.get_by_text("Использовано 25 % · осталось 75 %", exact=True).wait_for()
    await quota.get_by_text("Устарело", exact=True).wait_for()
    await quota.get_by_text("Доплата · Нет данных", exact=True).wait_for()
    await quota.get_by_role("rowheader", name="fixture-go").wait_for()
    assert await quota.locator('[data-label="Входные"]').text_content() == "0"
    assert await quota.locator('[data-label="Выходные"]').text_content() == "Нет данных"
    assert await quota.locator('[data-label="В кэш"]').text_content() == "3"
    assert await quota.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
    assert await quota.get_by_role("table").evaluate("e => e.scrollWidth <= e.parentElement.clientWidth + 1")
    await shared.shot(page, f"opencode-subscription-quota-{width}")
    period = quota.get_by_label("Период журнала")
    await period.select_option("168")
    await quota.get_by_text("За этот период в журнале нет завершённых запусков.").wait_for()
    last_reading = await quota.get_by_text("Последнее успешное чтение", exact=False).text_content()
    assert quota_reads == 1

    broker_unreachable = True
    login = settings.get_by_role("button", name="Обновить статус")
    await login.focus()
    await page.clock.fast_forward(300_000)
    await quota.get_by_role("status").filter(has_text="Не удалось обновить квоту.").wait_for()
    assert await login.evaluate("e => e === document.activeElement")
    assert await quota.get_by_text("Последнее успешное чтение", exact=False).text_content() == last_reading
    assert await period.input_value() == "168"
    assert quota_reads == 2
    unavailable = "Failed to load resource: the server responded with a status of 503 (Service Unavailable)"
    errors.remove(unavailable)
    broker_unreachable = False
    refresh = page.locator("button.tool[title=Обновить]")
    await refresh.click()
    await quota.get_by_text("Доступно", exact=True).wait_for()
    assert await period.input_value() == "168"
    assert quota_reads == 3

    quota_data = None
    await refresh.click()
    blank = quota.get_by_text("Данные квоты недоступны", exact=True)
    await blank.wait_for()
    broker_unreachable = True
    await refresh.click()
    retry = quota.get_by_role("button", name="Повторить", exact=True)
    await retry.wait_for()
    errors.remove(unavailable)
    broker_unreachable = False
    await retry.click()
    await blank.wait_for()
    assert await retry.count() == 0 and quota_reads == 6

    await close.click()
    await page.clock.fast_forward(300_000)
    assert await quota.count() == 0 and quota_reads == 6
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_subscription_cards_group_only_matching_provider_accounts(served, chromium, sqlite_db, width):
    page, errors = await shared.open_console(chromium, served, width, "#broker-subscriptions")
    mail = "subscription@example.test"
    codex = {**ACCOUNT, "email": mail}
    active = {**LEGACY_ACCOUNT, "account_id": "claude-2", "name": "Claude connected", "email": mail, "state": "ok"}
    old = {**LEGACY_ACCOUNT, "email": mail.upper()}
    requests = []

    async def data(route):
        path = urlsplit(route.request.url).path.removeprefix("/console/api/studio/broker/")
        requests.append((route.request.method, path))
        if path == "subscriptions":
            result = {"accounts": [old, codex, active, codex]}
        elif path == "subscriptions/claude-sub/owner/login" and route.request.method == "POST":
            result = {"id": 7, "state": "requested", "active": True}
        elif path == "subscription-logins/7/cancel":
            result = {"id": 7, "state": "cancelled", "active": False}
        else:
            result = {}
        await route.fulfill(json=result)

    await page.route("**/console/api/studio/broker/**", data)
    await page.reload()
    page.set_default_timeout(8000)
    cards = page.locator(".bs-card")
    claude = cards.filter(has_text="Claude connected")
    await claude.wait_for()
    assert await cards.count() == 2
    await claude.click()
    settings = page.get_by_role("complementary", name="Настройки подписки")
    profile = settings.get_by_label("Профиль входа")
    assert await profile.input_value() == "claude-2"
    assert await settings.evaluate("""element => {
      const cell = Number.parseFloat(getComputedStyle(element.parentElement).gridTemplateColumns.split(' ').at(-1));
      return Math.abs(element.getBoundingClientRect().width - cell) < 2;
    }""")
    if width == 1280:
        assert (await settings.bounding_box())["x"] > (await claude.bounding_box())["x"]
    else:
        assert not await claude.is_visible()
    await profile.select_option("owner")
    await settings.get_by_role("button", name="Войти", exact=True).click()
    await settings.get_by_role("button", name="Отменить вход").click()
    await settings.get_by_text("Вход отменён").wait_for()
    assert ("POST", "subscriptions/claude-sub/owner/login") in requests
    assert ("POST", "subscription-logins/7/cancel") in requests
    await settings.get_by_role("button", name="Закрыть настройки").click()
    await claude.wait_for()
    assert not errors
    await page.context.close()


async def test_model_card_opens_selected_provider_key_form(served, chromium, sqlite_db):
    page, errors = await shared.open_console(chromium, served, 375, "#models")
    model = {"id": "elevenlabs/eleven_multilingual_v2", "name": "Fixture ElevenLabs",
             "owned_by": "elevenlabs", "billing_type": "api", "capabilities": ["speech"],
             "price": {"usd_per_kchar": 0.08}}
    await page.route("**/console/api/studio/models", lambda route: route.fulfill(json=[model]))
    await page.route("**/console/api/studio/broker/providers",
                     lambda route: route.fulfill(json={"providers": [], "catalogue": CATALOGUE}))
    await page.reload()
    page.set_default_timeout(8000)
    await page.get_by_role("button", name="Fixture ElevenLabs", exact=False).click()
    await page.get_by_role("button", name="Ключи провайдера").click()
    dialog = page.get_by_role("dialog")
    await dialog.get_by_role("heading", name="Добавить ключ · ElevenLabs").wait_for()
    assert await dialog.get_by_label("Провайдер").input_value() == "elevenlabs"
    assert await dialog.get_by_label("Тариф ключа").input_value() == "paid"
    assert not errors
    await page.context.close()
