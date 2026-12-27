"""Входящие владельца в рабочем окне Офиса. Интеграция с Офисом и записью коннектора."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
INBOX_REQUESTS = re.compile(r"/console/api/inbox(?=$|\?|/[0-9]+/(?:task|expected)$)")

AT = "2026-12-15T04:00:00"
TASK = {"room": "main", "task_id": "T-free", "title": "Запрос в офисе", "state": "in_progress",
        "holder": "PM_Astra_Acer", "responsible": "dot"}
ITEM = {"id": "1", "source": "gmail", "at": AT, "title": "Запрос от команды", "text": "<b>Документ</b>",
        "decision": "action", "reason": "Ждут ответа", "importance": 0, "project": "Vera", "topics": ["Сверка"],
        "context": [{"id": "report", "title": "Отчёт за ноябрь"}], "memory": "В памяти", "task": None,
        "can_create": True}


def payload(task, older):
    sources = [
        {"id": source, "title": title, "connected": connected, "last_at": AT, "count_24h": 3,
         "detail": f"Источник {title}", "link": link}
        for source, title, connected, link in [
            ("gmail", "Почта", True, "/console/#sources"), ("telegram", "Telegram", False, None),
            ("office", "Офис", None, "https://outside.invalid"), ("vera", "Вера", True, None),
        ]
    ]
    return {
        "sources": sources, "next": None if older else "cursor-1",
        "counts": {"pending": 0, "action": 2, "memory": 1, "noise": 3, "work": 1,
                   "open": 3, "unclaimed": 1, "stuck": 1},
        "items": [{**ITEM, "task": task, "can_create": not task}] if not older else [
            {**ITEM, "id": "2", "title": "Старое сообщение", "task": TASK, "can_create": False}],
        "automation": {"enabled": True, "detail": "Приём включён"},
    }


@pytest.mark.parametrize("width", [320, 1280])
async def test_inbox_route_filter_and_enqueue(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 800}, reduced_motion="reduce",
                                         is_mobile=width < 500, has_touch=width < 500)
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    calls, posts, problems = [], [], []

    async def inbox(route):
        request = route.request
        if request.method == "POST":
            posts.append(urlsplit(request.url).path)
            await route.fulfill(json={"room": "main", "task_id": "T-free"})
            return
        query = parse_qs(urlsplit(request.url).query)
        calls.append(query)
        await route.fulfill(json=payload(TASK if posts else None, query.get("before")))

    await context.route(INBOX_REQUESTS, inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(7000)
    page.on("pageerror", lambda error: problems.append(str(error)))
    await page.goto(f"{served}/console/#inbox")
    view = browser.view(page, "inbox")
    await view.locator(".inbox-item").wait_for()
    assert page.url.endswith("#inbox")
    assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
    await browser.shot(page, f"{width}-inbox")
    assert calls[-1] == {"decision": ["undecided"], "cards": ["0"]}
    assert not await view.get_by_role("heading", name="Источники за сутки").count()
    assert not await view.get_by_role("button", name="Коннекторы", exact=True).count()
    await view.get_by_role("button", name="Лента", exact=True).click()
    await view.get_by_role("button", name="Фильтры", exact=True).click()
    source = view.get_by_label("Источник входящих")
    assert not await source.locator('option[value="office"]').count()
    await source.select_option("telegram")
    await source.select_option("gmail")
    await view.locator('[data-filter="action"]').click()
    search = view.get_by_role("searchbox")
    async with page.expect_response(lambda r: "q=" in r.url and "/api/inbox" in r.url):
        await search.fill("запрос")
    assert calls[-1] == {"source": ["gmail"], "decision": ["action"], "q": ["запрос"], "cards": ["0"]}
    await view.get_by_role("button", name="Старее").click()
    await view.get_by_text("Старое сообщение", exact=True).first.wait_for()
    assert calls[-1]["before"] == ["cursor-1"]
    await view.get_by_role("button", name="Новее").click()
    await view.locator('[data-id="1"] summary').click()
    await view.get_by_text("<b>Документ</b>", exact=True).wait_for()
    await view.get_by_text("Отчёт за ноябрь", exact=True).wait_for()
    assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
    async with page.expect_response(INBOX_REQUESTS):
        await page.get_by_role("button", name="Обновить раздел").click()
    assert await search.input_value() == "запрос"
    await view.get_by_role("button", name="Поставить в очередь").click()
    await page.locator('[data-card="task:main:T-free"]').wait_for()
    assert posts == ["/console/api/inbox/1/task"]
    await page.get_by_role("button", name="Назад", exact=True).click()
    # The actual lease holder is the single displayed executor, not the stale assignee.
    row = view.locator('[data-id="1"]')
    holder = row.locator(".inbox-person")
    await holder.wait_for()
    assert await holder.inner_text() == "PM Astra Acer"
    executor = row.locator(".inbox-path .inbox-step").filter(
        has=page.get_by_text("Исполнитель", exact=True))
    await executor.locator("dd").wait_for()
    assert await executor.count() == 1
    assert await executor.locator("dd").inner_text() == "PM Astra Acer"
    assert not await row.get_by_text("Отвечает", exact=True).count()
    assert not await row.get_by_text("Дот", exact=True).count()
    assert not await view.get_by_role("button", name="Поставить в очередь").count()
    await view.get_by_role("button", name="Открыть карточку").click()
    await page.locator('[data-card="task:main:T-free"]').wait_for()
    await page.get_by_role("button", name="Назад", exact=True).click()
    await view.get_by_role("button", name="Новая задача").click()
    await page.get_by_placeholder("Что нужно сделать?").fill("Поручение владельца")
    await page.get_by_placeholder("Как понять, что задача выполнена?").fill("Подготовлен отчёт")
    async with page.expect_request("**/api/studio/tasks") as saved:
        await page.get_by_role("button", name="Добавить в очередь").click()
    assert (await saved.value).post_data_json["title"] == "Поручение владельца"
    await page.locator('[data-card="task:main:T-free"]').wait_for()
    assert not problems
    await context.close()


async def test_office_card_is_on_the_board_not_in_real_inbox(served, chromium):
    page, errors = await browser.open_console(chromium, served, 375, "#inbox")
    page.set_default_timeout(5000)
    view = browser.view(page, "inbox")
    await view.get_by_text("Сообщений без решения нет.", exact=True).wait_for()
    await view.get_by_role("button", name="Ждут решения · 0", exact=True).wait_for()
    assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
    await browser.shot(page, "375-inbox-empty")
    for mode in ("Лента", "История"):
        async with page.expect_response(INBOX_REQUESTS):
            await view.get_by_role("button", name=mode, exact=True).click()
        await view.get_by_text("Входящих пока нет.", exact=True).wait_for()
        assert not await view.locator(".inbox-item").count()
    await view.get_by_role("button", name="Открыть доску задач", exact=True).click()
    board = browser.view(page, "tasks")
    await board.locator('[data-task="T-free"]').click()
    await page.locator('[data-card="task:main:T-free"]').wait_for()
    assert not errors
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_linked_messages_show_delivery_and_no_task_filters(served, chromium, width):
    ctx = await chromium.new_context(viewport={"width": width, "height": 870}, reduced_motion="reduce")
    await ctx.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(), "url": served}])
    calls = []

    async def route_inbox(route):
        params = parse_qs(urlsplit(route.request.url).query)
        calls.append(params)
        data = payload(None, False)
        data.update(owners={"Acer_Office": 1}, next=None, items=[])
        data["counts"].update(working=1, waiting=0, undecided=0)
        for group, title, extra in [
            ("unclaimed", "Проверить очередь входящих", {"delivery": True, "holder": "vera", "state": "waiting"}),
            ("stuck", "Показать вложения в карточке", {"holder": None, "state": "blocked",
                                                  "wait": "Нужен доступ к оригиналу файла"}),
            ("working", "Сверить расходы по карте", {"next": "Сопоставить операции с выпиской"}),
        ]:
            if params.get("decision") == ["undecided"]:
                continue
            task = {**TASK, "group": group, "title": title, "responsible": "Acer_Office", **extra}
            data["items"].append({**ITEM, "id": group, "task": task, "title": title})
        await route.fulfill(json=data)

    await ctx.route(INBOX_REQUESTS, route_inbox)
    page = await ctx.new_page()
    page.set_default_timeout(7000)
    try:
        await page.goto(f"{served}/console/#inbox")
        view = browser.view(page, "inbox")
        await view.get_by_text("Сообщений без решения нет.", exact=True).wait_for()
        assert not await view.locator(".inbox-item").count()
        await view.get_by_role("button", name="Лента", exact=True).click()
        await view.get_by_text("Доставляется", exact=True).wait_for()
        assert "Принял Вера" not in await view.inner_text()
        await view.get_by_text("Ждём, когда Acer Office подтвердит приём").wait_for()
        await browser.shot(page, f"{width}-feed")
        await view.get_by_role("button", name="Фильтры", exact=True).click()
        await view.get_by_label("Источник входящих").wait_for()
        assert not await view.get_by_label("Исполнитель", exact=True).count()
        for group in ("unclaimed", "working", "waiting", "stuck"):
            assert not await view.locator(f'[data-filter="{group}"]').count()
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
        async with page.expect_response(re.compile("decision=history")):
            await view.get_by_role("button", name="История", exact=True).click()
        assert not any("owner" in call for call in calls)
    finally:
        await ctx.close()


async def test_security_alert_marker_and_expected_button(served, chromium):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    posts, problems = [], []
    alert = {"system": "bybit", "action": "api_settings_changed", "hint": True, "expected": False}

    async def inbox(route):
        request = route.request
        if request.method == "POST":
            posts.append(urlsplit(request.url).path)
            alert["expected"] = True
            await route.fulfill(json={"owner_action_id": 7})
            return
        data = payload(None, None)
        plain = {**ITEM, "id": "3", "title": "Обычное письмо", "can_create": False}
        data["items"] = [{**ITEM, "security": dict(alert), "can_create": False}, plain]
        await route.fulfill(json=data)

    await context.route(INBOX_REQUESTS, inbox)
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    page = await context.new_page()
    page.set_default_timeout(7000)
    page.on("pageerror", lambda error: problems.append(str(error)))
    await page.goto(f"{served}/console/#inbox")
    view = browser.view(page, "inbox")
    await view.locator(".inbox-item").first.wait_for()
    marker = view.locator('[data-id="1"] .inbox-security')
    await marker.get_by_text("Безопасность: проверьте").wait_for()
    assert not await view.locator('[data-id="3"] .inbox-security').count()
    assert not await view.locator('[data-id="3"]').get_by_role("button", name="Это ожидаемо").count()
    await view.locator('[data-id="1"] summary').click()
    await view.get_by_text("Похоже на записанное вами действие").wait_for()
    await view.get_by_role("button", name="Это ожидаемо").click()
    await view.locator('[data-id="1"] .inbox-security[data-expected="true"]').wait_for()
    assert posts == ["/console/api/inbox/1/expected"]
    assert not await view.get_by_role("button", name="Это ожидаемо").count()
    assert not problems
    await context.close()
