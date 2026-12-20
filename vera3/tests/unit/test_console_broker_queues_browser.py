"""Broker chain management in the owner console."""
from __future__ import annotations

import json
import re

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

STEP = {"provider": "gemini", "timeout_ms": 8000}


def version(n: int, status: str, **extra) -> dict:
    return {"version": n, "status": status, "capability": "chat:fast", "steps": [STEP], "deadline_ms": 30000,
            "max_concurrency": None, "budget_usd_day": None, "data_policy": "personal_ok",
            "json_required": False, "note": None, "created_by": None, "created_at": None,
            "problems": [], **extra}


QUEUES = [
    {"name": "agent.t", "kind": "agent", "active_version": None, "owner_project_id": None,
     "versions": [version(1, "draft")]},
    {"name": "chat-fast", "kind": "system", "active_version": 0, "owner_project_id": None,
     "versions": [version(0, "builtin")]},
]


async def test_queues_view_locks_system_queue_and_checks_statically(served, chromium):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    calls: list[tuple[str, str]] = []

    async def api(route):
        request = route.request
        path = request.url.split("/api/studio/", 1)[1].split("?")[0]
        calls.append((request.method, path))
        if path == "broker/queues":
            body = QUEUES
        elif path == "broker/queues/chat-fast/stats":
            await route.fulfill(status=503, json={"detail": "unavailable"})
            return
        elif path.endswith("/stats"):
            body = {"jobs": 0, "spend_usd": 0, "answered": []}
        elif path.endswith("/check"):
            body = {"name": "agent.t", "version": 1, "problems": [], "ok": True, "live": False,
                    "steps": [{"step": 1, "provider": "gemini", "model": None, "timeout_ms": 8000}]}
        else:
            body = {}
        await route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    page.set_default_timeout(10000)
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    await page.goto(f"{served}/console/#queues")
    view = page.locator("[data-view=broker-queues], .bq-wrap").first
    await view.get_by_role("heading", name="Цепочки", exact=True).wait_for()
    await view.get_by_text("agent.t").first.click()
    await view.locator(".bq-activate").first.wait_for()           # a draft can be switched on
    await view.locator(".bq-check").first.click()
    await view.get_by_text("запросы к поставщикам не отправлялись").wait_for()
    assert ("POST", "broker/queues/agent.t/versions/1/check") in calls

    await view.get_by_role("button", name=re.compile("Быстрые ответы")).click()
    await view.get_by_text("Системная цепочка").wait_for()
    await view.get_by_text("Данные о расходе временно недоступны.").wait_for()
    assert await view.locator(".bq-activate").count() == 0        # no «Включить» for a system queue
    assert await view.locator("form").count() == 0               # editor is not offered
    assert not any(m == "POST" and "activate" in p for m, p in calls)
    assert not errors
    await context.close()


async def test_office_queue_draft_activation_and_first_rollback(served, chromium):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    steps = [
        {"provider": "codex-sub", "model": "codex-sub/gpt-6.2-astra", "timeout_ms": 20000},
        {"provider": "claude-sub", "model": "claude-sub/claude-sonnet-5-5", "timeout_ms": 15000},
        {"provider": "openrouter", "model": "openrouter/fixture:free", "tier": "free", "timeout_ms": 10000},
        {"provider": "gemini", "model": "gemini/fixture", "timeout_ms": 10000},
    ]
    names = ["Astra", "Sonnet", "Бесплатная модель", "Gemini fixture"]
    models = [{"id": step["model"], "name": title, "owned_by": step["provider"], "capabilities": ["chat:smart"],
               "billing_type": "subscription" if i < 2 else "api",
               "price": {"kind": "litellm", "input_usd_per_mtok": 1.5}}
              for i, (step, title) in enumerate(zip(steps, names, strict=True))]
    name, active, saved = "agent.office", None, False
    changes = []
    confirmations = []

    def queue():
        return {"name": name, "kind": "agent", "active_version": active,
                "rollback_to": 0 if active else None, "owner_project_id": None,
                "versions": [version(1, "active" if active else "draft",
                                     capability="chat:smart", deadline_ms=55000, steps=steps)]}

    async def api(route):
        nonlocal active, saved
        request = route.request
        path = request.url.split("/api/studio/", 1)[1].split("?")[0]
        body = {}
        if request.method == "POST":
            changes.append((path, request.post_data_json))
        if path == "broker/queues":
            body = [queue()] if saved else []
        elif path == "models":
            body = models
        elif path.endswith("/stats"):
            body = {"jobs": 0, "spend_usd": 0, "answered": []}
        elif path.endswith("/versions"):
            saved = True
            body = queue()
        elif path.endswith("/check"):
            body = {"ok": True, "live": False, "problems": [],
                    "steps": [{"step": i, **step} for i, step in enumerate(steps, start=1)]}
        elif path.endswith("/activate"):
            active = 1
            body = queue()
        elif path.endswith("/rollback"):
            active = None
            body = queue()
        await route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    async def accept_fixture_dialog(dialog):
        confirmations.append(dialog.message)
        await dialog.accept()

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    page.on("dialog", accept_fixture_dialog)
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_role("button", name="Новая цепочка").click()
    await view.get_by_label("Имя цепочки").fill(name)
    await view.get_by_label("Тип запроса").select_option("chat:smart")
    for i, step in enumerate(steps):
        if i:
            await view.get_by_role("button", name="Добавить шаг").click()
        row = view.locator(".bq-edit-step").nth(i)
        await row.get_by_role("button", name="Выбрать модель", exact=True).click()
        await page.get_by_role("dialog").get_by_role("button", name=names[i], exact=False).click()
    await view.get_by_text("Параметры", exact=True).click()
    await view.get_by_label("Дедлайн, с").fill("55")
    for i, step in enumerate(steps, start=1):
        await view.get_by_label(f"Таймаут шага {i}, с").fill(str(step["timeout_ms"] // 1000))
    await view.get_by_role("button", name="Сохранить черновик").click()
    await view.get_by_text("Черновик сохранён", exact=False).wait_for()
    assert changes[0] == (f"broker/queues/{name}/versions", {
        "capability": "chat:smart", "steps": steps, "deadline_ms": 55000,
        "json_required": False, "data_policy": "personal_ok", "kind": "agent",
    })
    await view.locator(".bq-check").click()
    await view.get_by_text("запросы к поставщикам не отправлялись").wait_for()
    await view.locator(".bq-activate").click()
    await view.get_by_text("Версия 1 включена").wait_for()
    await view.locator(".bq-rollback").click()
    await view.get_by_text("Цепочка откатена").wait_for()
    assert "выключенное состояние" in confirmations[-1]
    assert changes[-1][1]["expected_current"] == 1 and changes[-1][1]["to"] == 0
    assert await view.get_by_text("нет активной версии").count() == 1
    await context.close()


@pytest.mark.parametrize("touch", [False, True])
async def test_reorder_steps_and_keep_settings(served, chromium, touch):
    context = await chromium.new_context(viewport={"width": 375 if touch else 1280, "height": 880},
                                         has_touch=touch, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    steps = [
        {"provider": "codex-sub", "model": "codex-sub/gpt-6.1-terra", "timeout_ms": 20000,
         "follow_latest": True},
        {"provider": "claude-sub", "model": "claude-sub/claude-haiku-5-5", "timeout_ms": 8000},
        {"provider": "gemini", "tier": "free", "timeout_ms": 10000},
        {"provider": "groq", "model": "groq/pinned-model", "tier": "paid", "timeout_ms": 7500},
    ]
    history = [
        {"name": "agent.office", "kind": "agent", "active_version": 2,
         "versions": [version(2, "active", steps=steps, deadline_ms=48000, budget_usd_day=0.25,
                              json_required=True, data_policy="no_personal", max_concurrency=2),
                      version(1, "retired")]},
        {"name": "agent.pult-smoke", "kind": "agent", "active_version": None,
         "versions": [version(1, "retired")]},
        {**QUEUES[1], "editable": True},
    ]
    requests = []

    async def api(route):
        path = route.request.url.split("/api/studio/", 1)[1].split("?")[0]
        if path == "broker/queues":
            data = history
        elif path == "models":
            data = [
                {"id": "codex-sub/fixture-terra", "name": "Terra fixture", "owned_by": "codex-sub",
                 "capabilities": ["chat:fast"], "billing_type": "subscription", "available": True},
                {"id": "test/vision", "name": "Terra vision", "owned_by": "codex-sub", "capabilities": ["vision"]},
                {"id": "gemini/fixture", "name": "Gemini fixture", "owned_by": "gemini",
                 "capabilities": ["chat:fast"], "billing_type": "api"},
            ]
        elif path.endswith("/stats"):
            data = {"jobs": 0, "spend_usd": 0, "answered": []}
        elif path.endswith("/versions"):
            requests.append(route.request.post_data_json)
            data = history[0]
        else:
            data = {}
        await route.fulfill(json=data)

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_role("heading", name="Диспетчер Офиса").wait_for()
    assert not await view.locator(".bq-history").evaluate("(node) => node.open")
    assert not await view.locator(".bq-parameters").evaluate("(node) => node.open")
    assert await view.locator(".bq-row").first.evaluate("(node) => getComputedStyle(node).display") == "grid"
    assert not await view.locator(".bq-detail").evaluate(
        "(node) => [...node.childNodes].some((child) => child.nodeType === Node.TEXT_NODE)")
    assert await view.locator(".bq-detail").evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
    assert await view.locator(".bq-history").evaluate(
        "(node) => !!(node.closest('.bq-detail').querySelector('.bq-edit').compareDocumentPosition(node) & 4)")
    await browser.shot(page, f"broker-queues-editor-{375 if touch else 1280}")
    await view.get_by_role("button", name="Архив · 1").wait_for()
    assert await view.get_by_text("agent.pult-smoke", exact=True).count() == 0
    await view.get_by_role("button", name="Архив · 1").click()
    await view.get_by_text("agent.pult-smoke", exact=True).wait_for()
    await view.get_by_role("button", name="Скрыть архив").click()

    rows = view.locator(".bq-edit-step")
    grip = rows.first.get_by_role("button", name="Перетащить шаг 1", exact=False)
    target_grip = rows.nth(1).get_by_role("button", name="Перетащить шаг 2", exact=False)
    await rows.first.evaluate("""(first) => {
        const pane = first.closest(".bq-detail");
        const second = first.nextElementSibling;
        const midpoint = (first.getBoundingClientRect().top + second.getBoundingClientRect().bottom) / 2;
        pane.scrollTop += midpoint - (pane.getBoundingClientRect().top + pane.clientHeight / 2);
    }""")
    source = await grip.bounding_box()
    target = await target_grip.bounding_box()
    pane = await view.locator(".bq-detail").bounding_box()
    assert source and target and pane
    start, end = ({"x": point["x"] + point["width"] / 2, "y": point["y"] + point["height"] / 2}
                  for point in (source, target))
    for point in (start, end):
        assert pane["x"] < point["x"] < pane["x"] + pane["width"]
        assert pane["y"] < point["y"] < pane["y"] + pane["height"]
        assert await page.evaluate("({x, y}) => !!document.elementFromPoint(x, y)?.closest('.bq-grip')", point)
    if touch:
        devtools = await context.new_cdp_session(page)
        for kind, points in (("touchStart", [start]), ("touchMove", [end]), ("touchEnd", [])):
            await devtools.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
    else:
        await page.mouse.move(**start)
        await page.mouse.down()
        await page.mouse.move(**end, steps=8)
        await page.mouse.up()
    assert "claude-haiku-5-5" in await rows.first.locator(".bq-model-picker").inner_text()
    await rows.first.get_by_role("button", name="Перетащить шаг 1", exact=False).press("ArrowDown")
    assert "gpt-6.1-terra" in await rows.first.locator(".bq-model-picker").inner_text()
    await rows.first.get_by_role("button", name="Выбрать модель", exact=False).click()
    dialog = page.get_by_role("dialog")
    await dialog.get_by_label("Поиск модели").fill("Terra")
    await dialog.get_by_role("button", name="Terra fixture", exact=False).click()
    assert "Terra fixture" in await rows.first.locator(".bq-model-picker").inner_text()
    await rows.first.get_by_role("button", name="Перетащить шаг 1", exact=False).press("ArrowDown")
    await rows.nth(2).get_by_role("button", name="Выбрать модель", exact=False).click()
    await page.get_by_role("dialog").get_by_role("button", name="Gemini fixture", exact=False).click()
    await view.get_by_role("button", name="Сохранить черновик").click()
    await view.get_by_text("Черновик сохранён", exact=False).wait_for()
    assert requests[0] == {
        "capability": "chat:fast",
        "steps": [steps[1], {**steps[0], "model": "codex-sub/fixture-terra"},
                  {**steps[2], "model": "gemini/fixture"}, steps[3]],
        "deadline_ms": 48000, "max_concurrency": 2, "budget_usd_day": 0.25,
        "data_policy": "no_personal", "json_required": True,
    }

    await view.get_by_role("button", name=re.compile("Быстрые ответы")).click()
    await view.get_by_role("heading", name="Новая версия").wait_for()
    assert await view.get_by_label("Тип запроса").is_disabled()
    assert await view.get_by_label("Тип запроса").input_value() == "chat:fast"
    await context.close()


async def test_legacy_id_and_structured_defaults(served, chromium):
    context = await chromium.new_context(viewport={"width": 375, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    requests = []

    async def api(route):
        path = route.request.url.split("/api/studio/", 1)[1]
        payload = []
        if path == "models":
            payload = [{"id": "local/fixture", "name": "Локальная модель", "owned_by": "local",
                        "billing_type": "local", "capabilities": ["structured"]}]
        elif path.endswith("/versions"):
            requests.append(route.request.post_data_json)
            payload = {**QUEUES[0], "name": "agent.structured"}
        elif path.endswith("/stats"):
            payload = {"jobs": 0, "spend_usd": 0, "answered": []}
        await route.fulfill(json=payload)

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_role("button", name="Новая цепочка").click()
    await view.get_by_label("Имя цепочки").fill("agent.structured")
    await view.get_by_label("Тип запроса").select_option("structured")
    await view.get_by_role("button", name="Добавить шаг").click()
    rows = view.locator(".bq-edit-step")
    await view.get_by_text("Параметры", exact=True).click()
    await view.get_by_text("Модели вручную", exact=True).click()
    manuals = view.locator(".bq-manual-step")
    await manuals.first.get_by_label("Поставщик").fill("openrouter")
    await manuals.first.get_by_label("ID модели").fill("openrouter/fixture:free")
    await manuals.nth(1).get_by_label("Поставщик").fill("openrouter")
    await manuals.nth(1).get_by_label("ID модели").fill("openrouter/other:free")
    await rows.nth(1).get_by_role("button", name="Выбрать модель", exact=False).click()
    await page.get_by_role("dialog").get_by_role("button", name="Локальная модель", exact=False).click()
    await view.get_by_role("button", name="Сохранить черновик").click()
    await view.get_by_text("Черновик сохранён", exact=False).wait_for()
    assert requests == [{
        "capability": "structured", "kind": "agent", "deadline_ms": 30000,
        "json_required": True, "data_policy": "personal_ok",
        "steps": [{"provider": "openrouter", "model": "openrouter/fixture:free", "timeout_ms": 8000, "tier": "free"},
                  {"provider": "local", "model": "local/fixture", "timeout_ms": 8000}],
    }]
    await context.close()
