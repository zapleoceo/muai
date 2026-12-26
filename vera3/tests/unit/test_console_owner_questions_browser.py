"""Desktop question traffic and draft/stale behaviour on synthetic data."""
from __future__ import annotations

import asyncio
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

    # A confirmed signed-session expiry is not revocation (#1020). The banner
    # promises the draft is still there; the next sign-in must keep the same tab.
    await page.evaluate("window.__sameTab = 1")
    mode = 401
    await page.evaluate("emit('resync', {}, 100001)")
    notice = page.locator("#session-lost")
    await notice.wait_for()
    assert await notice.count() == 1
    assert await first.get_by_label("Ответ").input_value() == "Draft remains"
    assert await summary.locator(".ask").count() == 12
    assert await summary.locator(".load-stale, .load-error").count() == 0
    mode = 0
    await page.evaluate("dispatchEvent(new Event('focus'))")
    await notice.wait_for(state="detached")
    assert await first.get_by_label("Ответ").input_value() == "Draft remains"
    assert await page.evaluate("window.__sameTab") == 1

    await first.get_by_role("button", name="Ответить").click()
    await summary.get_by_role("heading", name="Тебя ждут 11 вопросов").wait_for()
    assert not any(path.startswith("tasks/") for path in calls)
    await summary.locator(".ask").first.get_by_label("Ответ").fill("Do not retain")
    mode = 403
    await page.evaluate("emit('resync', {}, 100002)")
    await summary.get_by_role("alert").filter(has_text="Нет доступа к вопросам.").wait_for()
    assert await summary.locator(".ask, .load-stale").count() == 0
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


@pytest.mark.parametrize("width", [390, 1280])
async def test_revoked_owner_session_forgets_question_draft(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.add_init_script(PROBES)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    await page.goto(f"{served}/console/#summary")
    summary = browser.view(page, "summary")
    answer = summary.get_by_label("Ответ")
    await answer.fill("Do not retain")

    async def revoked(route):
        # The fixture login must also be invalid on the redirected index page.
        await context.clear_cookies()
        await route.fulfill(status=401, json={"detail": "unauthorized"},
                            headers={"X-Vera-Session-Reason": "revoked"})

    await context.route("**/api/desktop/questions", revoked)
    await page.evaluate("emit('resync', {}, 100000)")
    await page.get_by_text("Войти через Telegram", exact=True).wait_for()
    assert await page.locator("#session-lost, .ask").count() == 0
    assert await answer.count() == 0
    await context.close()


@pytest.mark.parametrize("surface", ["desktop", "card"])
async def test_slow_task_queue_does_not_delay_question_or_card(served, chromium, surface):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": console_token(), "url": served}])
    await context.add_init_script(PROBES)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    address = "#summary" if surface == "desktop" else "#task:main:T-held"
    await page.goto(f"{served}/console/{address}")
    if surface == "desktop":
        displayed = browser.view(page, "summary").locator(".ask label")
    else:
        displayed = page.locator("[data-card='task:main:T-held'] h1")
    await displayed.filter(has_text="Выкатить пульт").wait_for()
    cursor = await page.evaluate("""async () => {
      const {store} = await import(new URL('store.js', document.querySelector('script[type=module]').src));
      return (await store.current('tasks')).cursor;
    }""")
    await page.evaluate("cursor => emit('hello', {topics: {tasks: String(cursor)}}, cursor)", cursor)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(route):
        started.set()
        await release.wait()
        await route.continue_()

    async def renamed(route):
        data = await (await route.fetch()).json()
        if surface == "desktop":
            for row in data["items"]:
                if (row["room"], row["task_id"]) == ("main", "T-held"):
                    row["title"] = "Свежее название"
        else:
            data["item"]["title"] = "Свежее название"
        await route.fulfill(json=data)

    await context.route(re.compile(r"/console/api/queue/changes\?"), slow)
    await context.route("**/api/desktop/questions" if surface == "desktop" else "**/api/tasks/main/T-held", renamed)
    try:
        await page.evaluate("cursor => emit('change', {topic: 'tasks', cursor: String(cursor + 1)}, cursor + 1)", cursor)
        await asyncio.wait_for(started.wait(), 10)
        # Before the held queue request is released, the visible title must update.
        await displayed.filter(has_text="Свежее название").wait_for(timeout=5000)
        assert not release.is_set()
    finally:
        release.set()
        await page.wait_for_load_state("networkidle")
        await context.close()
