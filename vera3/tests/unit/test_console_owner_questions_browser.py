"""Desktop question traffic and draft/stale behaviour on synthetic data."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from console_kit import console_token
from dashboard.console import session
from question_kit import for_the_owner
from test_console_live_store_browser import PROBES
from test_console_owner_questions import ask

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [390, 1280])
async def test_owner_list_one_request_draft_stale_denied_and_answer(served, chromium, width):
    for i in range(11):
        await ask(i)
    await for_the_owner()
    context = await chromium.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.add_init_script(PROBES)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(10000)
    calls = []

    def requested(request):
        if request.method == "GET" and "/console/api/" in request.url:
            calls.append(request.url.split("/console/api/")[1])

    page.on("request", requested)
    await page.goto(f"{served}/console/#summary")
    summary = browser.view(page, "summary")
    await summary.get_by_role("heading", name="Тебя ждут 12 вопросов").wait_for()
    assert calls.count("desktop/questions") == 1
    assert not any(path.startswith("tasks/") for path in calls)
    assert await browser.no_sideways_scroll(page)
    first = summary.locator(".ask").first
    await first.get_by_label("Ответ").fill("Draft remains")

    # Refresh after an unrelated task signal; do not ask for all detail cards.
    cursor = await page.evaluate("""async () => {
      const mod = await import(new URL('store.js', document.querySelector('script[type=module]').src));
      window.questionTestStore = mod;
      return (await mod.store.current('tasks')).cursor;
    }""")
    await page.evaluate("cursor => emit('hello', {topics: {tasks: String(cursor)}}, cursor)", cursor)
    await page.evaluate("cursor => emit('change', {topic: 'tasks', cursor: String(cursor + 1)}, cursor + 1)", cursor)
    await page.wait_for_function("document.querySelectorAll('.asks .ask').length === 12")
    await page.wait_for_load_state("networkidle")
    assert await first.get_by_label("Ответ").input_value() == "Draft remains"
    assert not any(path.startswith("tasks/") for path in calls)

    # Server denial must clear the question text and draft, unlike ordinary errors.
    mode = 503

    async def question_request(route):
        if mode:
            await route.fulfill(status=mode, json={"detail": "Synthetic failure"},
                                headers={"X-Vera-Session-Reason": "expired"} if mode == 401 else {})
        else:
            await route.continue_()

    await context.route("**/api/desktop/questions", question_request)
    await page.evaluate("emit('resync', {}, 100000)")
    await summary.locator(".load-stale").wait_for()
    assert await first.get_by_label("Ответ").input_value() == "Draft remains"
    mode = 0
    await summary.locator(".load-stale").get_by_role("button", name="Обновить").click()
    await summary.locator(".load-stale").wait_for(state="detached")
    assert await first.get_by_label("Ответ").input_value() == "Draft remains"

    await first.get_by_role("button", name="Ответить").click()
    await summary.get_by_role("heading", name="Тебя ждут 11 вопросов").wait_for()
    assert not any(path.startswith("tasks/") for path in calls)
    mode = 401 if width == 390 else 403
    await page.evaluate("emit('resync', {}, 100001)")
    await summary.locator(".ask").first.wait_for(state="detached")
    assert await summary.locator(".ask").count() == 0
    await context.close()


async def test_task_delta_invalidates_only_related_cached_detail(served, chromium):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.add_init_script(PROBES)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#summary")
    await browser.view(page, "summary").locator(".ask").first.wait_for()
    calls = []
    page.on("request", lambda r: calls.append(r.url) if "/api/tasks/main/" in r.url and r.method == "GET" else None)
    async def delta(route):
        await route.fulfill(json={"items": [], "removed": [["main", "T-free"]], "cursor": 777})
    await context.route(re.compile(r"/console/api/queue/changes\?"), delta)
    await page.evaluate("""async () => {
      const {store, taskData} = await import(new URL('store.js', document.querySelector('script[type=module]').src));
      await store.current('tasks');
      await taskData('main', 'T-held');
      await taskData('main', 'T-free');
      await store.topic('tasks', '777');
      await taskData('main', 'T-held');
      await taskData('main', 'T-free');
    }""")
    assert sum(url.endswith("/T-held") for url in calls) == 1
    assert sum(url.endswith("/T-free") for url in calls) == 2
    await context.close()
