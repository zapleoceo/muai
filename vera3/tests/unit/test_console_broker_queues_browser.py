"""Broker chain management in the owner console."""
from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

STEP = {"provider": "gemini", "timeout_ms": 8000}
SAVE = "Сохранить цепочку"
SAVED = "Цепочка сохранена и включена"
REVISION_CONTROLS = ".bq-history, .bq-check, .bq-activate, .bq-rollback"


def model_option(step: dict) -> str:
    return json.dumps([step["provider"], step["model"]], separators=(",", ":"))


def assert_save(body: dict, expected_current: int | None, **configuration) -> None:
    assert re.fullmatch("[0-9a-f]{32}", body["op"])
    assert body == {**configuration, "expected_current": expected_current, "op": body["op"]}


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


async def test_queues_view_hides_revision_controls_and_locks_system_queue(served, chromium):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    calls: list[tuple[str, str]] = []
    nightly = {"name": "agent.office.nightly", "kind": "agent", "active_version": 0,
               "owner_project_id": None, "editable": False,
               "versions": [version(0, "builtin", steps=[
                   {"provider": "gemini", "model": "gemini/nightly-fixture", "timeout_ms": 8000},
                   {"provider": "codex-sub", "model": "codex-sub/nightly-fixture", "timeout_ms": 60000},
               ])]}

    async def api(route):
        request = route.request
        path = request.url.split("/api/studio/", 1)[1].split("?")[0]
        calls.append((request.method, path))
        if path == "broker/queues":
            body = [*QUEUES, nightly]
        elif path == "models":
            body = []
        elif path == "broker/queues/chat-fast/stats":
            await route.fulfill(status=503, json={"detail": "unavailable"})
            return
        elif path.endswith("/stats"):
            body = {"jobs": 1, "spend_usd": 0, "last_served_model": "confirmed-model",
                    "answered": [{"step": "provider/alias", "count": 1, "share": 1}]}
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
    await view.get_by_role("button", name=SAVE).wait_for()
    await view.get_by_text("Последняя подтверждённая модель за сутки — confirmed-model", exact=True).wait_for()
    await view.get_by_text("Выбранный шаг provider/alias", exact=False).wait_for()
    assert await view.locator(REVISION_CONTROLS).count() == 0
    assert await view.get_by_text(re.compile(r"История версий|Черновик|нет активной версии")).count() == 0

    await view.get_by_role("button", name=re.compile("Быстрый чат")).click()
    await view.get_by_text("Системная цепочка").wait_for()
    await view.get_by_text("Версия 0").wait_for()
    await view.get_by_text("Данные о расходе временно недоступны.").wait_for()
    assert await view.locator("form").count() == 0

    await view.get_by_role("button", name=re.compile("Ночной аналитик")).click()
    await view.get_by_role("heading", name="Ночной аналитик", exact=True).wait_for()
    assert await view.locator("form").count() == 0
    assert await view.get_by_role("button", name=SAVE).count() == 0
    assert await view.locator(".bq-steps").inner_text() == (
        "gemini/nightly-fixture · 8 с → codex-sub/nightly-fixture · 60 с")
    assert all(method == "GET" for method, _ in calls)
    assert not errors
    await context.close()


async def test_office_queue_saves_and_activates_in_one_request(served, chromium):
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
    name = "agent.office"
    saved = False
    changes = []

    def queue():
        return {"name": name, "kind": "agent", "active_version": 1, "owner_project_id": None,
                "versions": [version(1, "active",
                                     capability="chat:smart", deadline_ms=55000, steps=steps)]}

    async def api(route):
        nonlocal saved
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
        elif path.endswith("/save"):
            saved = True
            body = queue()
        await route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_role("button", name="Новая цепочка").click()
    await view.get_by_label("Имя цепочки").fill(name)
    assert not await view.get_by_label("Тип запроса").is_visible()
    for i, step in enumerate(steps):
        if i:
            await view.get_by_role("button", name="Добавить шаг").click()
        picker = view.get_by_role("combobox", name=f"Модель шага {i + 1}")
        await picker.select_option(model_option(step))
    assert not await view.get_by_label("Дедлайн, с").is_visible()
    for i, step in enumerate(steps, start=1):
        await view.get_by_label(f"Таймаут шага {i}, с").fill(str(step["timeout_ms"] // 1000))
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(SAVED, exact=True).wait_for()
    await view.get_by_text("За сутки нет подтверждённых данных о модели ответа.", exact=True).wait_for()
    assert [path for path, _ in changes] == [f"broker/queues/{name}/save"]
    assert_save(changes[0][1], None, **{
        "steps": steps,
        "json_required": False, "data_policy": "personal_ok", "kind": "agent",
    })
    await view.get_by_role("heading", name="Диспетчер", exact=True).wait_for()
    assert await view.locator(REVISION_CONTROLS).count() == 0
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
                {"id": "codex-sub/fixture-gone", "name": "Gone fixture", "owned_by": "codex-sub", "offered": False,
                 "capabilities": ["chat:fast"], "billing_type": "subscription", "available": True},
                {"id": "test/vision", "name": "Terra vision", "owned_by": "codex-sub", "capabilities": ["vision"]},
                {"id": "gemini/fixture", "name": "Gemini fixture", "owned_by": "gemini",
                 "capabilities": ["chat:fast"], "billing_type": "api"},
            ]
        elif path.endswith("/stats"):
            data = {"jobs": 0, "spend_usd": 0, "answered": []}
        elif path.endswith("/save"):
            requests.append(route.request.post_data_json)
            data = history[0]
        else:
            data = {}
        await route.fulfill(json=data)

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_role("heading", name="Диспетчер", exact=True).wait_for()
    assert await view.locator(REVISION_CONTROLS).count() == 0
    assert not await view.locator(".bq-parameters").evaluate("(node) => node.open")
    assert await view.locator(".bq-row").first.evaluate("(node) => getComputedStyle(node).display") == "grid"
    assert not await view.locator(".bq-detail").evaluate(
        "(node) => [...node.childNodes].some((child) => child.nodeType === Node.TEXT_NODE)")
    assert await view.locator(".bq-detail").evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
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
    assert steps[1]["model"] in await rows.first.locator(".bq-model-picker option:checked").inner_text()
    await rows.first.get_by_role("button", name="Перетащить шаг 1", exact=False).press("ArrowDown")
    picker = view.get_by_role("combobox", name="Модель шага 1")
    assert steps[0]["model"] in await picker.locator("option:checked").inner_text()
    await picker.locator("option", has_text="Terra fixture").wait_for(state="attached")
    assert await picker.locator("option", has_text="Terra vision").count() == 0
    assert await picker.locator("option", has_text="Gone fixture").count() == 0
    assert await picker.locator("optgroup").count() > 0
    await picker.select_option(model_option({**steps[0], "model": "codex-sub/fixture-terra"}))
    await rows.first.get_by_role("button", name="Перетащить шаг 1", exact=False).press("ArrowDown")
    await view.get_by_role("combobox", name="Модель шага 3").select_option(
        model_option({**steps[2], "model": "gemini/fixture"}))
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(SAVED, exact=True).wait_for()
    assert len(requests) == 1
    assert_save(requests[0], 2, **{
        "steps": [steps[1], {**steps[0], "model": "codex-sub/fixture-terra"},
                  {**steps[2], "model": "gemini/fixture"}, steps[3]],
        "max_concurrency": 2, "budget_usd_day": 0.25,
        "data_policy": "no_personal", "json_required": True,
    })

    await view.get_by_role("button", name=re.compile("Быстрый чат")).click()
    await view.get_by_role("button", name=SAVE).wait_for()
    assert await view.get_by_label("Тип запроса").is_disabled()
    assert await view.get_by_label("Тип запроса").input_value() == "chat:fast"
    await context.close()


async def test_added_model_raises_a_full_deadline(served, chromium):
    """24.12: шаги 90 и 30 с занимали весь дедлайн 120 с, и любая добавленная модель получала отказ 422."""
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    steps = [{"provider": "codex-sub", "model": "codex-sub/gpt-6.1-terra", "timeout_ms": 90000},
             {"provider": "gemini", "model": "gemini/fixture", "tier": "free", "timeout_ms": 30000}]
    haiku = {"provider": "claude-sub", "model": "claude-sub/claude-haiku-5-5"}
    models = [{"id": step["model"], "name": step["model"], "owned_by": step["provider"],
               "capabilities": ["chat:sales"]} for step in [*steps, haiku]]
    config = {"capability": "chat:sales", "json_required": False, "data_policy": "personal_ok"}
    queue = {"name": "agent.sniffer", "kind": "request_type", "active_version": 5, "owner_project_id": None,
             "versions": [version(5, "active", steps=steps, deadline_ms=120000, **config)]}
    requests = []

    async def api(route):
        path = route.request.url.split("/api/studio/", 1)[1].split("?")[0]
        payload = [queue] if path == "broker/queues" else models if path == "models" else []
        if path.endswith("/stats"):
            payload = {"jobs": 0, "spend_usd": 0, "answered": []}
        elif path.endswith("/save"):
            requests.append(route.request.post_data_json)
            sent = {k: requests[-1][k] for k in ("steps", "deadline_ms")}
            payload = {**queue, "active_version": 6, "versions": [version(6, "active", **sent, **config)]}
        await route.fulfill(json=payload)

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_role("button", name="Добавить шаг").click()
    await view.get_by_role("combobox", name="Модель шага 3").select_option(model_option(haiku))
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(SAVED + ". Дедлайн увеличен до 180 с по сумме таймаутов.", exact=True).wait_for()
    assert len(requests) == 1
    assert_save(requests[0], 5, steps=[*steps, {**haiku, "timeout_ms": 60000}], deadline_ms=180000, **config)
    await context.close()


async def test_manual_subscription_step_and_raised_deadline_after_a_failed_save(served, chromium):
    """Проверка #705: модель подписки, введённая вручную, получала 8 с, а поднятый дедлайн при отказе
    сохранения молча оставался в поле."""
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    steps = [{"provider": "codex-sub", "model": "codex-sub/gpt-6.1-terra", "timeout_ms": 90000},
             {"provider": "gemini", "model": "gemini/fixture", "tier": "free", "timeout_ms": 30000}]
    haiku = {"provider": "claude-sub", "model": "claude-sub/claude-haiku-5-5"}
    models = [{"id": step["model"], "name": step["model"], "owned_by": step["provider"],
               "capabilities": ["chat:sales"]} for step in steps]
    config = {"capability": "chat:sales", "json_required": False, "data_policy": "personal_ok"}
    queue = {"name": "agent.sniffer", "kind": "request_type", "active_version": 5, "owner_project_id": None,
             "versions": [version(5, "active", steps=steps, deadline_ms=120000, **config)]}
    requests = []

    async def api(route):
        path = route.request.url.split("/api/studio/", 1)[1].split("?")[0]
        payload = [queue] if path == "broker/queues" else models if path == "models" else []
        if path.endswith("/stats"):
            payload = {"jobs": 0, "spend_usd": 0, "answered": []}
        elif path.endswith("/save"):
            requests.append(route.request.post_data_json)
            if len(requests) == 1:
                await route.fulfill(status=409, json={"detail": "Цепочку уже изменили."})
                return
            sent = {k: requests[-1][k] for k in ("steps", "deadline_ms")}
            payload = {**queue, "active_version": 6, "versions": [version(6, "active", **sent, **config)]}
        await route.fulfill(json=payload)

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_role("button", name="Добавить шаг").click()
    await view.get_by_text("Параметры", exact=True).click()
    await view.get_by_text("Модели вручную", exact=True).click()
    manual = view.locator(".bq-manual-step").nth(2)
    timeout = view.get_by_label("Таймаут шага 3, с")
    await manual.get_by_label("Поставщик").fill("gemini")
    await manual.get_by_label("ID модели").fill("gemini/fixture-2")
    assert await timeout.input_value() == "8"
    await manual.get_by_label("Поставщик").fill(haiku["provider"])
    await manual.get_by_label("ID модели").fill(haiku["model"])
    assert await timeout.input_value() == "60"
    await view.get_by_role("button", name=SAVE).click()
    refused = view.get_by_text("Цепочку уже изменили. Дедлайн увеличен до 180 с по сумме таймаутов, "
                               "но цепочка не сохранена.", exact=True)
    await refused.wait_for()
    seen = "el => { const r = el.getBoundingClientRect(); return el.contains(document.elementFromPoint(r.x + 5, r.y + 5)); }"
    assert await refused.evaluate(seen)  # кнопка внизу длинной формы, сообщение вверху
    assert await view.get_by_label("Дедлайн, с").input_value() == "180"
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(SAVED + ". Дедлайн увеличен до 180 с по сумме таймаутов.", exact=True).wait_for()
    assert len(requests) == 2
    for body in requests:
        assert_save(body, 5, steps=[*steps, {**haiku, "timeout_ms": 60000}], deadline_ms=180000, **config)
    assert not errors
    await context.close()


@asynccontextmanager
async def _sales_chain(served, chromium, steps, *, refusals=0):
    """Открытая цепочка с дедлайном 120 с; первые refusals сохранений получают отказ."""
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    config = {"capability": "chat:sales", "json_required": False, "data_policy": "personal_ok"}
    queue = {"name": "agent.sniffer", "kind": "request_type", "active_version": 5, "owner_project_id": None,
             "versions": [version(5, "active", steps=steps, deadline_ms=120000, **config)]}
    models = [{"id": step["model"], "name": step["model"], "owned_by": step["provider"],
               "capabilities": ["chat:sales"]} for step in [*steps, HAIKU]]
    requests = []

    async def api(route):
        path = route.request.url.split("/api/studio/", 1)[1].split("?")[0]
        payload = [queue] if path == "broker/queues" else models if path == "models" else []
        if path.endswith("/stats"):
            payload = {"jobs": 0, "spend_usd": 0, "answered": []}
        elif path.endswith("/save"):
            requests.append(route.request.post_data_json)
            if len(requests) <= refusals:
                await route.fulfill(status=409, json={"detail": "Цепочку уже изменили."})
                return
            sent = {k: requests[-1][k] for k in ("steps", "deadline_ms")}
            payload = {**queue, "active_version": 6, "versions": [version(6, "active", **sent, **config)]}
        await route.fulfill(json=payload)

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_text("Параметры", exact=True).click()
    await view.get_by_text("Модели вручную", exact=True).click()
    yield view, requests
    await context.close()


HAIKU = {"provider": "claude-sub", "model": "claude-sub/claude-haiku-5-5"}
TERRA = {"provider": "codex-sub", "model": "codex-sub/gpt-6.1-terra", "timeout_ms": 90000}
FREE = {"provider": "gemini", "model": "gemini/fixture", "tier": "free", "timeout_ms": 30000}


async def test_a_timeout_set_by_a_person_stays_eight_seconds(served, chromium):
    """Сохранённые 8 с и 8 с, введённые руками, не поднимает ни правка модели, ни смена поставщика."""
    steps = [{**HAIKU, "timeout_ms": 8000}, {**FREE, "timeout_ms": 8000}]
    async with _sales_chain(served, chromium, steps) as (view, _):
        first, second = (view.get_by_label(f"Таймаут шага {n}, с") for n in (1, 2))
        saved, plain = (view.locator(".bq-manual-step").nth(n) for n in (0, 1))
        await saved.get_by_label("ID модели").press_sequentially("x")
        assert await first.input_value() == "8"
        provider = saved.get_by_label("Поставщик")
        await provider.press("End")
        await provider.press("Backspace")
        await provider.press_sequentially("b")
        assert await first.input_value() == "8"
        await second.fill("9")
        await second.fill("8")
        await plain.get_by_label("Поставщик").fill("codex-sub")
        await plain.get_by_label("ID модели").press_sequentially("x")
        await view.get_by_role("combobox", name="Модель шага 2").select_option(model_option(HAIKU))
        assert await second.input_value() == "8"


async def test_an_untouched_timeout_is_raised_once(served, chromium):
    async with _sales_chain(served, chromium, [TERRA, {**FREE, "timeout_ms": 8000}]) as (view, _):
        timeout, step = view.get_by_label("Таймаут шага 2, с"), view.locator(".bq-manual-step").nth(1)
        await step.get_by_label("Поставщик").fill("claude-sub")
        assert await timeout.input_value() == "60"
        await timeout.fill("8")
        await step.get_by_label("ID модели").press_sequentially("x")
        assert await timeout.input_value() == "8"


RAISED = "Цепочку уже изменили. Дедлайн увеличен до 180 с по сумме таймаутов, но цепочка не сохранена."


async def _refused_with_a_third_step(view):
    await view.get_by_role("button", name="Добавить шаг").click()
    await view.get_by_role("combobox", name="Модель шага 3").select_option(model_option(HAIKU))
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(RAISED, exact=True).wait_for()


async def test_the_raised_deadline_is_named_at_every_refusal(served, chromium):
    async with _sales_chain(served, chromium, [TERRA, FREE], refusals=3) as (view, requests):
        await _refused_with_a_third_step(view)
        async with view.page.expect_response(re.compile("/save$")):
            await view.get_by_role("button", name=SAVE).click()
        await view.get_by_text(RAISED, exact=True).wait_for()
        await view.get_by_label("Дедлайн, с").fill("200")  # теперь это выбор человека
        await view.get_by_role("button", name=SAVE).click()
        await view.get_by_text("Цепочку уже изменили.", exact=True).wait_for()
        await view.get_by_role("button", name=SAVE).click()
        await view.get_by_text(SAVED, exact=True).wait_for()
        assert [body["deadline_ms"] for body in requests] == [180000, 180000, 200000, 200000]


@pytest.mark.parametrize("way", ["delete", "shorten"])
async def test_the_deadline_comes_back_when_the_raise_is_not_needed(served, chromium, way):
    async with _sales_chain(served, chromium, [TERRA, FREE], refusals=1) as (view, requests):
        await _refused_with_a_third_step(view)
        if way == "delete":
            await view.get_by_role("button", name="Удалить шаг 3").click()
        else:
            await view.get_by_label("Таймаут шага 1, с").fill("30")
            await view.get_by_label("Таймаут шага 1, с").blur()
        await view.get_by_text("Дедлайн снова 120 с: сумма таймаутов в него укладывается.", exact=True).wait_for()
        assert await view.get_by_label("Дедлайн, с").input_value() == "120"
        await view.get_by_role("button", name=SAVE).click()
        await view.get_by_text(SAVED, exact=True).wait_for()
        assert [body["deadline_ms"] for body in requests] == [180000, 120000]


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
        elif path.endswith("/save"):
            requests.append(route.request.post_data_json)
            payload = {**QUEUES[0], "name": "agent.structured", "active_version": 1,
                       "versions": [version(1, "active", **{
                           k: v for k, v in requests[0].items() if k not in {"op", "expected_current", "kind"}
                       })]}
        elif path.endswith("/stats"):
            payload = {"jobs": 0, "spend_usd": 0, "answered": []}
        await route.fulfill(json=payload)

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_role("button", name="Новая цепочка").click()
    await view.get_by_label("Имя цепочки").fill("agent.structured")
    await view.get_by_label("Тип", exact=True).select_option("request_type")
    await view.get_by_label("Тип запроса").select_option("structured")
    await view.get_by_role("button", name="Добавить шаг").click()
    await view.get_by_text("Параметры", exact=True).click()
    await view.get_by_text("Модели вручную", exact=True).click()
    manuals = view.locator(".bq-manual-step")
    await manuals.first.get_by_label("Поставщик").fill("openrouter")
    await manuals.first.get_by_label("ID модели").fill("openrouter/fixture:free")
    await manuals.nth(1).get_by_label("Поставщик").fill("openrouter")
    await manuals.nth(1).get_by_label("ID модели").fill("openrouter/other:free")
    await view.get_by_role("combobox", name="Модель шага 2").select_option(
        model_option({"provider": "local", "model": "local/fixture"}))
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(SAVED, exact=True).wait_for()
    assert len(requests) == 1
    assert_save(requests[0], None, **{
        "capability": "structured", "kind": "request_type", "deadline_ms": 30000,
        "json_required": True, "data_policy": "personal_ok",
        "steps": [{"provider": "openrouter", "model": "openrouter/fixture:free", "timeout_ms": 8000, "tier": "free"},
                  {"provider": "local", "model": "local/fixture", "timeout_ms": 8000}],
    })
    await context.close()


async def test_video_queue_filters_catalogue_and_keeps_form_on_save_error(served, chromium):
    context = await chromium.new_context(viewport={"width": 375, "height": 850}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    name = "video.generate"
    model = "gemini/gemini-omni-1.2-flash"
    video_model = {
        "id": model, "name": "Omni Flash", "owned_by": "gemini", "capabilities": ["video"],
        "billing_type": "api", "output_modalities": ["video"],
        "price": {"kind": "override", "input_usd_per_mtok": 1.5, "output_usd_per_mtok": 12},
    }
    versions, writes = [], []
    active = None

    def queue():
        return {"name": name, "kind": "request_type", "active_version": active,
                "versions": versions}

    async def api(route):
        nonlocal active
        request = route.request
        path = request.url.split("/api/studio/", 1)[1].split("?")[0]
        if request.method == "POST":
            writes.append((path, request.post_data_json))
        if path == "broker/queues":
            result = [queue()] if versions else []
        elif path == "models":
            result = [video_model,
                      {**video_model, "id": "heygen/fixture", "owned_by": "heygen", "name": "HeyGen fixture"},
                      {**video_model, "id": "vivix/fixture", "owned_by": "vivix", "name": "Vivix fixture"},
                      {**video_model, "id": "gemini/unpriced", "name": "Unpriced fixture", "price": {}},
                      {**video_model, "id": "gemini/unavailable", "name": "Unavailable fixture",
                       "available": False},
                      {**video_model, "id": "gemini/chat", "name": "Chat fixture",
                       "capabilities": ["chat:fast"]}]
        elif path.endswith("/save"):
            if len(writes) == 2:
                await route.fulfill(status=422, json={"detail": "В этой цепочке недоступна выбранная модель."})
                return
            active = len(versions) + 1
            versions.insert(0, version(active, "active", **{
                k: v for k, v in request.post_data_json.items() if k not in {"op", "expected_current", "kind"}
            }))
            result = queue()
        elif path.endswith("/stats"):
            result = {"jobs": 0, "spend_usd": 0, "answered": []}
        else:
            await route.fulfill(status=404, json={"detail": "Unexpected fixture request"})
            return
        await route.fulfill(json=result)

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_role("button", name="Новая цепочка").click()
    await view.get_by_label("Имя цепочки").fill(name)
    await view.get_by_label("Тип", exact=True).select_option("request_type")
    await view.get_by_role("button", name="Добавить шаг").click()
    await view.get_by_text("Параметры", exact=True).click()
    await view.get_by_label("Дедлайн, с").fill("54")
    capability = view.get_by_label("Тип запроса")
    await capability.select_option("video")
    assert await view.locator(".bq-edit-step").count() == 1
    assert await view.get_by_role("button", name="Добавить шаг").is_enabled()
    assert not await view.get_by_label("Дневной бюджет, USD").is_visible()
    assert not await view.get_by_label("Формат ответа").is_visible()
    assert not await view.get_by_text("Модели вручную").is_visible()
    assert await view.locator(".bq-detail").evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
    assert await view.get_by_label("Дедлайн, с").input_value() == "420"
    assert await view.get_by_label("Таймаут шага 1, с").input_value() == "420"
    await capability.select_option("chat:fast")
    assert await view.locator(".bq-edit-step").count() == 2
    assert await view.get_by_label("Дедлайн, с").input_value() == "54"
    await capability.select_option("video")
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text("Выберите видеомодель для каждого шага.").wait_for()
    assert writes == []
    picker = view.get_by_role("combobox", name="Модель шага 1")
    option = model_option({"provider": "gemini", "model": model})
    await picker.locator("option", has_text="Omni Flash").wait_for(state="attached")
    assert await picker.locator("optgroup option").count() == 1
    await picker.select_option(option)
    await view.get_by_label("Дедлайн, с").fill("300")
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text("Сумма таймаутов шагов должна укладываться в дедлайн.").wait_for()
    assert writes == []
    await view.get_by_label("Дедлайн, с").fill("420")
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(SAVED, exact=True).wait_for()
    first = {"capability": "video", "kind": "request_type", "deadline_ms": 420000,
             "steps": [{"provider": "gemini", "model": model, "tier": "paid", "timeout_ms": 420000}]}
    queue_path = f"broker/queues/{name}/save"
    assert [path for path, _ in writes] == [queue_path]
    assert_save(writes[0][1], None, **first)
    await view.get_by_text("Параметры", exact=True).click()
    await view.get_by_label("Дедлайн, с").fill("385")
    await view.get_by_label("Таймаут шага 1, с").fill("385")
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text("В этой цепочке недоступна выбранная модель.").wait_for()
    assert await view.get_by_label("Дедлайн, с").input_value() == "385"
    assert await view.get_by_label("Таймаут шага 1, с").input_value() == "385"
    assert await picker.input_value() == option
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(SAVED, exact=True).wait_for()
    assert [path for path, _ in writes] == [queue_path] * 3
    assert writes[0][1]["op"] != writes[1][1]["op"] == writes[2][1]["op"]
    for _, body in writes[1:]:
        assert_save(body, 1, capability="video", deadline_ms=385000,
                    steps=[first["steps"][0] | {"timeout_ms": 385000}])
    assert not errors
    await context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_an_agent_chain_is_models_order_and_timeouts(served, chromium, width):
    """24.12: у агента нет ни типа запроса, ни общего дедлайна, а отказ Брокера не теряет правку."""
    context = await chromium.new_context(viewport={"width": width, "height": 880}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    steps = [TERRA, {**HAIKU, "timeout_ms": 60000}, FREE]
    config = {"capability": "chat:sales", "json_required": False, "data_policy": "personal_ok"}
    queue = {"name": "agent.sniffer", "kind": "agent", "active_version": 6, "owner_project_id": None,
             "versions": [version(6, "active", steps=steps, deadline_ms=180000, run_deadline_ms=210000, **config)]}
    models = [{"id": step["model"], "name": step["model"], "owned_by": step["provider"],
               "capabilities": ["chat:sales"]} for step in steps]
    models += [{"id": "gemini/eyes", "name": "Eyes", "owned_by": "gemini", "capabilities": ["vision"]},
               {"id": "gemini/clips", "name": "Clips", "owned_by": "gemini", "capabilities": ["video"]}]
    requests, old_broker = [], "Цепочка не сохранена: Брокер ещё не обновлён"

    async def api(route):
        path = route.request.url.split("/api/studio/", 1)[1].split("?")[0]
        payload = [queue] if path == "broker/queues" else models if path == "models" else []
        if path.endswith("/stats"):
            payload = {"jobs": 0, "spend_usd": 0, "answered": []}
        elif path.endswith("/save"):
            requests.append(route.request.post_data_json)
            if len(requests) == 1:
                await route.fulfill(status=422, json={"detail": old_broker})
                return
            payload = queue
        await route.fulfill(json=payload)

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(f"{served}/console/#queues")
    view = page.locator(".bq-wrap").first
    await view.get_by_text("Всего до 210 с", exact=False).wait_for()
    for hidden in ("Тип запроса", "Дедлайн, с"):
        assert not await view.get_by_label(hidden).is_visible()
    last = view.get_by_label("Таймаут шага 3, с")
    assert await last.is_visible() and await last.input_value() == "30"
    await last.fill("45")
    await view.get_by_text("Всего до 225 с", exact=False).wait_for()
    assert await view.locator(".bq-detail").evaluate("(node) => node.scrollWidth <= node.clientWidth + 1")
    for i in (1, 2, 3):   # 15 с на всю цепочку: повторы, а с ними и срок больше 60 с, Брокер оставляет
        await view.get_by_label(f"Таймаут шага {i}, с").fill("5")
    await view.get_by_text("Всего до 61 с", exact=False).wait_for()
    for i, seconds in enumerate(("90", "60", "45"), 1):
        await view.get_by_label(f"Таймаут шага {i}, с").fill(seconds)
    await browser.shot(page, f"broker-queues-agent-{width}")
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(old_broker, exact=True).wait_for()
    assert await last.input_value() == "45"
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(SAVED, exact=True).wait_for()
    for body in requests:
        assert_save(body, 6, steps=[*steps[:2], {**FREE, "timeout_ms": 45000}], json_required=False,
                    data_policy="personal_ok")
    await view.get_by_role("button", name="Новая цепочка").click()
    picker = view.get_by_role("combobox", name="Модель шага 1")
    await picker.locator("option", has_text="Eyes").wait_for(state="attached")
    assert await picker.locator("option", has_text="Clips").count() == 0
    await view.get_by_text("Всего до 38 с", exact=False).wait_for()
    assert not errors
    await context.close()


async def test_queue_calculations_without_dom(served, chromium):
    """Сроки, черновики, проверка и тело сохранения считаются без формы."""
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async () => {
          const c = await import('./static/js/views/broker-queue-calc.js');
          const fresh = c.formDrafts(null);
          const video = c.formDrafts({capability: 'video', deadline_ms: 200000,
            steps: [{provider: 'gemini', model: 'm', timeout_ms: 100000}]});
          const tier = (step, model) => { c.setModelTier(step, model); return step.tier ?? null; };
          return {
            fresh: [fresh.sourceIsVideo, fresh.otherDraft, fresh.videoDraft],
            video: [video.sourceIsVideo, video.otherDraft.deadline, video.videoDraft.deadline,
              video.videoDraft.steps === video.initialSteps],
            kept: [c.keptMs(null, []), c.keptMs({deadline_ms: 90000}, [{timeout_ms: 20000}]),
              c.keptMs({deadline_ms: 90000}, [{timeout_ms: 100000}]),
              c.keptMs({deadline_ms: 30000}, [{timeout_ms: 50000}])],
            needed: c.neededMs([{timeout_ms: 0}, {timeout_ms: 5000}]),
            total: [c.totalMs([{timeout_ms: 20000}], 0), c.totalMs([{timeout_ms: 20000}], 90000)],
            add: [c.videoStepTimeout([{timeout_ms: 3400000}]), c.videoStepTimeout([{timeout_ms: 3500000}])],
            problems: [
              c.stepsProblem({steps: [{provider: 'g'}], video: true, needed: 1, deadlineMs: 2}),
              c.stepsProblem({steps: [{provider: 'g', model: 'a'}, {provider: 'g', model: 'a'}], video: true,
                needed: 1, deadlineMs: 2}),
              c.stepsProblem({steps: [{provider: 'g', model: 'a'}], video: true, needed: 3, deadlineMs: 2}),
              c.stepsProblem({steps: [{provider: ''}], video: false, needed: 3, deadlineMs: 2}),
              c.stepsProblem({steps: [{provider: 'g'}], video: false, needed: 3, deadlineMs: 2})],
            agent: c.saveBody({queue: {active_version: 3}, agent: true, video: false, steps: [{provider: 'p'}],
              capability: 'structured', deadlineMs: 30000, output: 'auto', dataPolicy: 'personal_ok',
              concurrency: '', budget: '', budgetNumber: NaN}),
            created: c.saveBody({queue: undefined, agent: false, video: false, steps: [{provider: 'p', timeout_ms: 9000}],
              capability: 'structured', deadlineMs: 40000, output: 'auto', dataPolicy: 'no_personal',
              concurrency: '2', budget: '0', budgetNumber: 0, kind: 'request_type'}),
            tiers: [tier({tier: 'free'}, {id: 'x', owned_by: 'codex-sub'}),
              tier({}, {id: 'a:free', owned_by: 'openrouter'}), tier({tier: 'free'}, {id: 'b', owned_by: 'gemini'}),
              tier({tier: 'free'}, {id: 'l', owned_by: 'ollama', billing_type: 'local'})],
            editable: ['system', 'agent', 'request_type'].flatMap(kind =>
              [undefined, false, true].map(editable => c.editable({kind, editable}))),
            archived: [c.archived({kind: 'agent', active_version: null, name: 'agent.smoke', versions: []}),
              c.archived({kind: 'agent', active_version: null, name: 'agent.x', versions: []}),
              c.archived({kind: 'agent', active_version: null, name: 'agent.x', versions: [{status: 'retired'}]})],
            text: c.stepText({provider: 'openrouter', model: 'openrouter/m:free', tier: 'free', timeout_ms: 8000,
              follow_latest: true}),
          };
        }""")
        assert found == {
            "fresh": [False, {"steps": [{"provider": "", "timeout_ms": 8000}], "deadline": 30},
                      {"steps": [{"provider": "", "tier": "paid", "timeout_ms": 420000}], "deadline": 420}],
            "video": [True, 30, 200, True],
            "kept": [0, 90000, 60001, 0],
            "needed": 13000,
            "total": [50000, 90000],
            "add": [{"used": 3400000, "timeout": 200000}, {"used": 3500000, "timeout": 100000}],
            "problems": ["Выберите видеомодель для каждого шага.", "Выберите разные видеомодели для каждого шага.",
                         "Сумма таймаутов шагов должна укладываться в дедлайн.",
                         "Выберите модель или укажите поставщика для каждого шага.", None],
            "agent": {"expected_current": 3, "steps": [{"provider": "p", "timeout_ms": 8000}],
                      "json_required": False, "data_policy": "personal_ok"},
            "created": {"expected_current": None, "steps": [{"provider": "p", "timeout_ms": 9000}],
                        "capability": "structured", "deadline_ms": 40000, "json_required": True,
                        "data_policy": "no_personal", "max_concurrency": 2, "budget_usd_day": 0,
                        "kind": "request_type"},
            "tiers": [None, "free", "free", None],
            "editable": [False, False, True, True, False, True, True, False, True],
            "archived": [True, False, True],
            "text": "openrouter/m:free · бесплатно · 8 с · автообновление",
        }
        assert errors == []
    finally:
        await page.context.close()


async def test_opencode_is_offered_in_every_chain(served, chromium):
    """Its models are in the shared catalogue of the Broker, like Claude and Codex."""
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    sonnet = {"provider": "claude-sub", "model": "claude-sub/claude-sonnet-5-5", "timeout_ms": 90000}
    opencode = {"provider": "opencode-sub", "model": "opencode-sub/glm-5.3", "timeout_ms": 300000}
    models = [{"id": sonnet["model"], "name": "Sonnet", "owned_by": "claude-sub", "capabilities": ["chat:smart"],
               "billing_type": "subscription"},
              *({"id": f"opencode-sub/{name}", "name": f"OpenCode {name}", "owned_by": "opencode-sub",
                 "billing_type": "subscription", "capabilities": ["chat:smart"], "available": True}
                for name in ("glm-5.3", "kimi-k3"))]
    saves = []

    def queue(name):
        return {"name": name, "kind": "agent", "active_version": 1, "owner_project_id": None, "editable": True,
                "versions": [version(1, "active", capability="chat:smart", deadline_ms=90000, steps=[sonnet])]}

    async def api(route):
        path = route.request.url.split("/api/studio/", 1)[1].split("?")[0]
        if route.request.method == "POST":
            saves.append((path, route.request.post_data_json))
        body = ([queue("agent.office.qa"), queue("agent.office")]
                if path == "broker/queues" else models if path == "models"
                else queue("agent.office.qa") if path.endswith("/save") else {})
        await route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    await context.route(re.compile(r"/console/api/studio/"), api)
    page = await context.new_page()
    page.set_default_timeout(10000)
    await page.goto(f"{served}/console/#queues")
    view = page.locator("[data-view=broker-queues], .bq-wrap").first
    picker = view.get_by_label("Модель шага 2")
    for name in ("agent.office", "agent.office.qa"):
        await view.get_by_text(name, exact=True).first.click()
        await view.get_by_role("button", name="Добавить шаг").click()
        await picker.locator("option", has_text="Sonnet").wait_for(state="attached")
        assert await picker.locator("option", has_text="OpenCode").count() == 2
    await picker.select_option(model_option(opencode))
    assert await view.get_by_label("Таймаут шага 2, с").input_value() == "300"
    await view.get_by_role("button", name=SAVE).click()
    await view.get_by_text(SAVED).wait_for()
    [(path, body)] = saves
    assert path == "broker/queues/agent.office.qa/save" and body["steps"] == [sonnet, opencode]
    await context.close()
