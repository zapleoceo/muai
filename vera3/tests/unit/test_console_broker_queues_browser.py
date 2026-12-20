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
    await view.get_by_role("heading", name="Цепочки Брокера").wait_for()
    await view.get_by_text("agent.t").first.click()
    await view.locator(".bq-activate").first.wait_for()           # a draft can be switched on
    await view.locator(".bq-check").first.click()
    await view.get_by_text("запросы к поставщикам не отправлялись").wait_for()
    assert ("POST", "broker/queues/agent.t/versions/1/check") in calls

    await view.get_by_text("chat-fast").first.click()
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
        {"provider": "gemini", "tier": "free", "timeout_ms": 10000},
        {"provider": "gemini", "tier": "paid", "timeout_ms": 10000},
    ]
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
    await view.get_by_label("Дедлайн, с").fill("55")
    for i, step in enumerate(steps):
        if i:
            await view.get_by_role("button", name="Добавить шаг").click()
        row = view.locator(".bq-edit-step").nth(i)
        await row.get_by_label("Поставщик").fill(step["provider"])
        if "model" in step:
            await row.get_by_label("Модель").fill(step["model"])
        if "tier" in step:
            await row.get_by_label("Ключи").select_option(step["tier"])
        await row.get_by_label("Таймаут шага, с").fill(str(step["timeout_ms"] // 1000))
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
