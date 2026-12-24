"""Виртуальный офис проверяется с настоящего рабочего стола и синтетическим журналом."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser
from dashboard.console import session
from playwright.async_api import Error, expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def _open(chromium, served, width, fixtures):
    context = await chromium.new_context(viewport={"width": width, "height": 840}, reduced_motion="no-preference")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    if fixtures.get("initial_work"):
        await context.add_init_script("""localStorage.setItem("console.kanban",
                                                                JSON.stringify({area: "work"}));""")

    async def activities(route):
        at = datetime.now(UTC).isoformat()
        fixtures["activity_read"] = True
        prior = {"id": "synthetic-prior", "at": at, "kind": "handoff_accept", "label": "Передача",
                 "room": "main", "task_id": "T-held", "title": "Синтетическая карточка",
                 "offer_id": "offer-1", "source": {"agent": "dispatcher"}, "target": {"agent": "finance"}}
        items = [prior]
        if event := fixtures.get("new_event"):
            items.insert(0, {**prior, **event})
        await route.fulfill(json={"generated_at": at, "broker": [], "items": items, "handoffs": items})

    async def inbox(route):
        params = parse_qs(urlsplit(route.request.url).query)
        if params.get("area") == ["work"] and params.get("decision") == ["undecided"]:
            fixtures.setdefault("work_inbox", asyncio.Event()).set()
        if fixtures["inbox_error"]:
            await route.fulfill(status=503, json={"detail": "Синтетический сбой"})
            if gate := fixtures.get("inbox_failed_response"):
                gate.set()
        else:
            await route.fulfill(json={"generated_at": datetime.now(UTC).isoformat(), "etag": "virtual-office-test",
                                      "items": fixtures.get("inbox_items", []), "next": None, "clarifications": [],
                                      "counts": {"undecided": fixtures.get("undecided", 0)},
                                      "owners": {}, "sources": [], "projects": [], "sla": {}})

    async def agents(route):
        at = datetime.now(UTC).isoformat()
        if started := fixtures.get("agents_started"):
            started.set()
        try:
            if release := fixtures.get("agents_release"):
                await release.wait()
            await route.fulfill(json={
                "generated_at": at, "accounts": [], "managed": [],
                "dispatcher": {"available": True, "alive": True, "pulse_at": at,
                               "host": "SYNTHETIC_PRIVATE_HOST", "model_served": "SYNTHETIC_PRIVATE_MODEL"},
            })
        except Error:
            # The client is also allowed to cancel an obsolete private request.
            if "agents_release" not in fixtures:
                raise
        finally:
            if finished := fixtures.get("agents_finished"):
                finished.set()

    async def board(route):
        now = datetime.now(UTC)
        future = (now + timedelta(minutes=10)).isoformat()
        expired = (now - timedelta(minutes=10)).isoformat()

        def card(room, key, area, title, holder, session_name, deadline, state="in_progress"):
            return {"room": room, "task_id": key, "area": area, "title": title, "state": state,
                    "created_at": now.isoformat(), "priority": 2, "asks_owner": False,
                    "holder": {"agent": holder, "session": session_name, "lease_until": deadline}}

        items = [
            card("main", "FIXTURE-SAME", "work", "WORK_ROW_SENTINEL", "office_executor", "fixture-codex", future),
            card("other-fixture", "FIXTURE-SAME", "personal", "PERSONAL_ROW_SENTINEL", "finance", "fixture-fin", future),
            card("main", "FIXTURE-DELIVERY", "work", "VERA_DELIVERY_SENTINEL", "vera", None, future),
            card("main", "FIXTURE-EXPIRED", "work", "EXPIRED_ROLE_SENTINEL", "pm", "fixture-pm", expired,
                 "lease_expired"),
            card("main", "FIXTURE-DUET", "personal", "DUET_ROW_SENTINEL", "claude-duet", "fixture-duet", future),
        ]
        items = [item for item in items if item["task_id"] != fixtures.get("closed_task")]
        await route.fulfill(json={"generated_at": now.isoformat(), "items": items, "cursor": 0,
                                  "completed_count": 98765, "done_day": {}, "done_projects": {}})

    async def board_delta(route):
        now = datetime.now(UTC)
        await route.fulfill(json={"generated_at": now.isoformat(), "items": [], "cursor": 0,
                                  "removed": [], "completed_count": 98765, "done_day": {}, "done_projects": {}})

    async def archived(route):
        params = parse_qs(urlsplit(route.request.url).query)
        await route.fulfill(json={"items": [], "total": 2 if params.get("area") == ["work"] else 98765, "next": None})

    async def delayed_sla(route):
        fixtures["sla_started"].set()
        await fixtures["sla_release"].wait()
        try:
            await route.fulfill(json={"target_pct": 90, "development": {"share_pct": 67, "target_s": 30}})
        except Error:
            # Re-aiming may cancel the stale request instead of ignoring its response.
            pass
        finally:
            fixtures["sla_finished"].set()

    async def delayed_financier(route):
        try:
            await fixtures["financier_release"].wait()
            await route.fulfill(json={"available": True, "queue": 0})
        except Error:
            pass  # A timed-out request must not hide independent metrics.

    if "financier_release" in fixtures:
        await context.route("**/console/api/finance/financier", delayed_financier)
    await context.route("**/console/api/agents/activity", activities)
    if fixtures.get("scope_board"):
        await context.route("**/console/api/queue/board", board)
        await context.route(re.compile(r"/console/api/queue/changes(?:\?|$)"), board_delta)
        await context.route(re.compile(r"/console/api/queue/completed(?:\?|$)"), archived)
    if "sla_started" in fixtures:
        await context.route(re.compile(r"/console/api/sla(?:\?|$)"), delayed_sla)
    if "agents_started" in fixtures:
        await context.route("**/console/api/agents", agents)
    await context.route(re.compile(r"/console/api/inbox(?:\?|$)"), inbox)
    for pattern, answer in fixtures.get("routes", {}).items():
        await context.route(pattern, answer)
    page = await context.new_page()
    errors = []
    if "record_requests" in fixtures:
        page.on("request", lambda request: fixtures["record_requests"].append(urlsplit(request.url).path))
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(f"{served}/console/", wait_until="domcontentloaded")
    return page, errors


@pytest.mark.parametrize("width", [320, 1280])
async def test_virtual_office_desktop_navigation_and_empty_queue(served, chromium, width):
    release = asyncio.Event()
    page, errors = await _open(chromium, served, width, {"inbox_error": False, "financier_release": release})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office).to_be_visible()
        queue = office.locator("[data-vo-metric=inbox]")
        await expect(queue).to_have_attribute("data-state", "fresh")
        await expect(queue.locator("strong")).to_have_text("0")
        release.set()
        await expect(office.locator(".vo-route[data-active=true]")).to_have_count(0)
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"virtual-office-{width}")

        dispatcher = office.locator("[data-vo-zone=dispatch]")
        await dispatcher.click()
        panel = office.locator("#vo-dept-detail")
        await expect(panel).to_be_visible()
        await expect(panel.locator(".vo-facts")).not_to_contain_text(re.compile("null|undefined"))
        await expect(page.locator("dialog[aria-label='Паспорт роли']")).to_have_count(0)
        await page.keyboard.press("Escape")
        await expect(panel).not_to_be_visible()
        await expect(office.locator("[data-vo-dept-open=dispatch]")).to_be_focused()
        collapse = office.locator("[data-vo-control=collapse]")
        await collapse.click()
        await expect(office.locator("#vo-content")).not_to_be_visible()
        await collapse.click()
        await expect(office.locator("#vo-content")).to_be_visible()

        await office.locator("[data-vo-open=inbox]").click()
        await expect(office.locator("[data-vo-department-detail]")).to_be_visible()
        await office.locator("[data-vo-dept-window=dispatch]").click()
        await page.wait_for_url("**/#inbox")
        await expect(browser.view(page, "inbox")).to_be_visible()
        await page.get_by_role("button", name="Рабочий стол", exact=True).click()
        await expect(office).to_be_visible()
        await office.locator("[data-vo-open=tasks]").click()
        await expect(office.locator("[data-vo-department-detail]")).to_be_visible()
        # Карточку из общей заготовки держит claude: это сессия разработки.
        await expect(office.locator("[data-vo-dept-window=dev]")).to_be_enabled()
        await _open_owner_tasks(office)
        await page.wait_for_url("**/#tasks")
        await expect(browser.view(page, "tasks")).to_be_visible()
        assert not errors
    finally:
        release.set()
        await page.context.close()


async def test_virtual_office_shows_zero_only_from_a_fresh_answer(served, chromium):
    fixtures = {"inbox_error": True, "inbox_failed_response": asyncio.Event()}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        queue = office.locator("[data-vo-metric=inbox]")
        refresh = office.locator("[data-vo-control=refresh]")
        await asyncio.wait_for(fixtures["inbox_failed_response"].wait(), timeout=10)
        await expect(queue).to_have_attribute("data-state", "unknown")
        await expect(queue.locator("strong")).not_to_have_text("0")

        fixtures["inbox_error"] = False
        await refresh.click()
        await expect(queue).to_have_attribute("data-state", "fresh")
        await expect(queue.locator("strong")).to_have_text("0")

        fixtures["inbox_error"] = True
        await refresh.click()
        await expect(queue).to_have_attribute("data-state", "stale")
        await expect(queue.locator("strong")).to_have_text("неизвестно")
        assert not errors
    finally:
        await page.context.close()


async def test_virtual_office_only_animates_new_confirmed_scoped_transfer(served, chromium):
    fixtures = {"inbox_error": False}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        queue = office.locator("[data-vo-metric=inbox]")
        refresh = office.locator("[data-vo-control=refresh]")
        routes = office.locator(".vo-route[data-active=true][data-mode=confirmed]")
        await expect(queue).to_have_attribute("data-state", "fresh")
        await expect(office.locator(".vo-feed li")).to_have_count(1)
        await expect(routes).to_have_count(0)
        assert fixtures.get("activity_read")
        # Постоянная линия связи строится только из подтверждённого события журнала.
        await expect(office.locator(".vo-link")).to_have_count(1)
        await expect(office.locator(".vo-link[data-from=dispatch][data-to=finance]")).to_have_count(1)
        await expect(office.locator("[data-vo-room=dispatch][data-talking]")).to_have_count(1)
        # Минимальный вид: ни декоративной мебели, ни выдуманного примера маршрута.
        await expect(office.locator(".vo-furniture, [data-vo-control=demo], .vo-queue")).to_have_count(0)

        # A different room may contain the same task ID: it cannot light up our map.
        fixtures["new_event"] = {"id": "synthetic-wrong-room", "room": "another-fixture-room"}
        async with page.expect_response(re.compile(r"/console/api/agents/activity$")):
            await refresh.click()
        await expect(refresh).to_be_enabled()
        await expect(routes).to_have_count(0)

        fixtures["new_event"] = {"id": "synthetic-new"}
        await refresh.click()
        await expect(routes).to_have_count(1)
        await expect(office.locator(".vo-route-info")).to_contain_text("Диспетчер → Финансист")
        # Предложение и запись без номера не выдаются за состоявшуюся передачу.
        for event, words in (({"kind": "offer_sent", "offer_id": "offer-2"}, "Финансист · предложено"),
                             ({"offer_id": None}, "Финансист · без номера")):
            fixtures["new_event"] = {"id": "synthetic-" + words, **event}
            await refresh.click()
            await expect(office.locator(".vo-route-info")).to_contain_text(words)
            await expect(routes).to_have_count(0)
        # Этап без передачи подсвечивает агента и не рисует выдуманный маршрут.
        fixtures["new_event"] = {"id": "synthetic-step", "kind": "claimed", "label": "Задача принята",
                                 "source": {"agent": "finance"}, "target": None}
        await refresh.click()
        await expect(office.locator("[data-vo-room=finance][data-pulse]")).to_have_count(1)
        await expect(office.locator(".vo-route-info")).to_contain_text("Финансист · Задача принята")
        await expect(routes).to_have_count(0)
        await page.evaluate("""async () => (await import("/console/static/js/area.js")).saveArea("work")""")
        await expect(office.locator(".vo-route-info")).not_to_contain_text("Диспетчер → Финансист")
        await expect(routes).to_have_count(0)
        await expect(office.locator(".vo-feed li")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()



@pytest.mark.parametrize("width", [320, 1280])
async def test_virtual_office_work_only_reads_scoped_data_and_shows_departments(served, chromium, width):
    fixtures = {"inbox_error": False, "initial_work": True, "record_requests": [], "scope_board": True}
    page, errors = await _open(chromium, served, width, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        queue = office.locator("[data-vo-metric=inbox]")
        await expect(office.locator(".vo-scope")).to_contain_text("Работа")
        await expect(queue).to_have_attribute("data-state", "fresh")
        await expect(queue.locator("strong")).to_have_text("0")
        assert fixtures["work_inbox"].is_set()
        # Выбора области в виджете нет, но сохранённый фильтр виден и снимается одной кнопкой.
        await expect(office.locator("select")).to_have_count(0)
        await expect(page.locator("#vo-unified-dashboard")).to_have_count(0)
        await expect(office.locator("[data-vo-room=dot]")).not_to_be_visible()
        for department in ("dispatch", "pm", "finance", "otk", "dev", "vera"):
            await expect(office.locator(f"[data-vo-department={department}]")).to_be_visible()
        await expect(office.locator("[data-vo-department=finance]")).to_have_attribute("data-state", "unknown")
        await office.locator("[data-vo-open=inbox]").click()
        await expect(office.locator("[data-vo-dept-window=dispatch]")).to_be_disabled()
        await expect(office.locator("[data-vo-department=dev] strong")).to_have_text("1")
        # Точка у агента — его реальная карточка с действующей арендой; просроченная аренда точки не даёт.
        await expect(office.locator("[data-vo-department=dev] .vo-tasks i[data-s=work]")).to_have_count(1)
        await expect(office.locator("[data-vo-department=dev] .vo-doing")).to_have_text("WORK_ROW_SENTINEL")
        await expect(office).not_to_contain_text(re.compile("PERSONAL_ROW_SENTINEL|DUET_ROW_SENTINEL"))
        await expect(office.locator("[data-vo-department=pm] .vo-tasks i")).to_have_count(0)
        await expect(office.locator("[data-vo-department=finance] .vo-tasks i")).to_have_count(0)
        await expect(office.locator(".vo-link")).to_have_count(0)
        await expect(office.locator("[data-vo-department=vera]")).to_have_attribute("data-state", "unknown")
        await expect(office.locator("[data-vo-department=pm]")).to_have_attribute("data-state", "unknown")

        refresh = office.locator("[data-vo-control=refresh]")
        async with page.expect_response(re.compile(r"/console/api/inbox\?.*area=work")):
            await refresh.click()
        forbidden = {"/console/api/agents", "/console/api/agents/activity", "/console/api/finance/financier"}
        assert forbidden.isdisjoint(fixtures["record_requests"])
        await office.locator("[data-vo-dept-open=dev]").click()
        panel = office.locator("[data-vo-department-detail=dev]")
        await expect(panel).to_be_visible()
        await expect(panel.locator(".vo-dept-leases li")).to_have_count(1)
        # Область уходит на сервер: он решает, можно ли назвать источник рабочей карточки.
        await page.route("**/console/api/tasks/main/FIXTURE-SAME", lambda route: route.fulfill(
            json={"events": [], "questions": [], "actions": []}))
        async with page.expect_request(re.compile(r"/tasks/main/FIXTURE-SAME/origin\?area=work$")):
            await panel.locator(".vo-card").click()
        await expect(panel).not_to_contain_text("PERSONAL_ROW_SENTINEL")
        await office.locator("[data-vo-dept-window=dev]").click()
        await page.wait_for_url("**/#tasks")
        task_view = browser.view(page, "tasks")
        await expect(task_view.get_by_label("Тип")).to_have_value("work")
        await expect(task_view.locator(".kcard")).to_have_count(1)
        await expect(task_view).to_contain_text("WORK_ROW_SENTINEL")
        await expect(task_view).not_to_contain_text(re.compile("PERSONAL_ROW_SENTINEL|VERA_DELIVERY_SENTINEL|98765"))
        await expect(task_view.locator(".ksla")).not_to_be_visible()
        await page.get_by_role("button", name="Рабочий стол", exact=True).click()
        await _open_owner_tasks(office)
        await _expect_work_tasks(task_view)
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


async def test_virtual_office_shows_what_each_agent_is_doing(served, chromium):
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "scope_board": True})
    try:
        office = page.locator("#launcher .vo-office")
        for room, title in (("duet", "DUET_ROW_SENTINEL"), ("finance", "PERSONAL_ROW_SENTINEL")):
            node = office.locator(f"[data-vo-room={room}]")
            await expect(node.locator(".vo-tasks i[data-s=work]")).to_have_count(1)
            await expect(node.locator(".vo-doing")).to_have_text(title)
        # Просроченная аренда не работа: у координатора нет ни точки, ни названия.
        await expect(office.locator("[data-vo-room=pm] .vo-tasks i")).to_have_count(0)
        await expect(office.locator("[data-vo-room=pm] .vo-doing")).to_have_text("")
        # Измеренный ноль не занимает место, но неизвестное значение остаётся видимым.
        await expect(office.locator("[data-vo-metric=inbox]")).to_have_attribute("data-state", "fresh")
        await expect(office.locator("[data-vo-metric=inbox]")).not_to_be_visible()
        await expect(office.locator("[data-vo-metric=total]")).to_be_visible()
        assert not errors
    finally:
        await page.context.close()


async def test_virtual_office_shows_the_finish_of_a_card_that_left_the_board(served, chromium):
    fixtures = {"inbox_error": False, "scope_board": True}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        refresh = office.locator("[data-vo-control=refresh]")
        total = office.locator("[data-vo-metric=total] strong")
        await expect(total).to_have_text("5")
        await expect(refresh).to_be_enabled()
        await refresh.click()
        fixtures["closed_task"] = "FIXTURE-DUET"
        fixtures["new_event"] = {"id": "synthetic-done", "kind": "done", "label": "Задача выполнена",
                                 "task_id": "FIXTURE-DUET", "source": {"agent": "claude-duet"}, "target": None}
        await refresh.click()
        await expect(office.locator("[data-vo-room=duet][data-pulse]")).to_have_count(1)
        await expect(total).to_have_text("4")
        await expect(office.locator(".vo-route-info")).to_contain_text("Duet · Задача выполнена")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [320, 1280])
async def test_virtual_office_lists_unclaimed_and_closed_cards(served, chromium, width):
    fixtures = {"inbox_error": False, "scope_board": True}
    page, errors = await _open(chromium, served, width, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        asked, total_closed = [], [40]

        async def archive(route):
            asked.append(parse_qs(urlsplit(route.request.url).query))
            # Сервер отдаёт сутки, а следом архив: старая карточка в список за сутки не входит.
            items = [{"room": "main", "task_id": f"DONE-{n}", "area": "work", "title": f"Закрытая {n:02}", "state": "done",
                      "asks_owner": False, "holder": None, "closed_24h": n > 0} for n in range(40, -1, -1)]
            await route.fulfill(json={"generated_at": datetime.now(UTC).isoformat(), "tab": "done", "cursor": 0,
                                      "items": items, "counts": {}, "done_day": {"all": total_closed[0]},
                                      "done_projects": {}})

        async def task(route):
            await route.fulfill(json={"questions": [], "actions": [], "events": [
                {"id": n, "kind": kind, "agent": "claude", "at": f"2026-12-22T10:0{n}:00", "text": None, "data": None}
                for n, kind in enumerate(("created", "claimed", "qa_passed", "qa_deployed", "done"), 1)]})

        async def origin(route):
            await route.fulfill(json={"state": "none", "channel": None, "at": None})

        await page.route(re.compile(r"/console/api/queue\?tab=done"), archive)
        await page.route("**/console/api/tasks/main/DONE-3", task)
        await page.route("**/console/api/tasks/main/DONE-3/origin", origin)

        # Число сводки и список за ним считаются одним правилом.
        total = office.locator("[data-vo-metric=total]")
        await expect(total.locator("strong")).to_have_text("5")
        await total.click()
        panel = office.locator("[data-vo-department-detail=total]")
        await expect(panel.locator(".vo-card")).to_have_count(5)
        await panel.get_by_label("Найти карточку").fill("duet_row")
        await expect(panel.locator(".vo-card")).to_have_count(1)
        await expect(panel.locator(".vo-card")).to_contain_text("DUET_ROW_SENTINEL")

        await office.locator("[data-vo-metric=closed]").click()
        panel = office.locator("[data-vo-department-detail=closed]")
        cards = panel.locator(".vo-card")
        await expect(panel.get_by_label("Найти карточку")).to_have_value("")
        await expect(cards).to_have_count(8)
        more = panel.locator("[data-vo-control=more]")
        await more.click()
        await expect(cards).to_have_count(28)
        await more.click()
        await expect(cards).to_have_count(40)
        await expect(more).to_have_count(0)
        assert asked == [{"tab": ["done"]}]
        await expect(panel).not_to_contain_text("Закрытая 00")
        await expect(panel).not_to_contain_text("Показаны последние")
        await panel.get_by_label("Найти карточку").fill("Закрытая 03")
        await expect(cards).to_have_count(1)
        await cards.click()
        await expect(panel.locator(".vo-path li b")).to_have_text(
            ["Поставлена", "Взята", "ОТК принял", "Выложена", "Готово"])
        await expect(panel.locator(".vo-path")).to_contain_text("входящее сообщение не привязано")
        await expect(panel.locator(".vo-path")).not_to_contain_text("нет записей")
        assert await browser.no_sideways_scroll(page)

        # Список короче числа сводки только с явным пояснением.
        total_closed[0] = 130
        await office.locator("[data-vo-metric=closed]").click()
        await office.locator("[data-vo-metric=closed]").click()
        await expect(panel).to_contain_text("Показаны последние 40 из 130")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [320, 1280])
async def test_virtual_office_inbox_number_opens_the_same_messages(served, chromium, width):
    def message(number):
        return {"id": f"{number:019}", "event_number": str(number), "title": f"Синтетическое письмо {number}",
                "text": "BODY_SENTINEL", "source": "gmail", "at": "2026-12-23T10:00:00Z"}

    fixtures = {"inbox_error": False, "undecided": 5, "inbox_items": [message(n) for n in range(905, 900, -1)]}
    page, errors = await _open(chromium, served, width, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        metric = office.locator("[data-vo-metric=inbox]")
        await expect(metric.locator("strong")).to_have_text("5")
        await metric.click()
        panel = office.locator("[data-vo-department-detail=inbox]")
        await expect(panel.locator(".vo-card")).to_have_count(5)
        await expect(panel.locator(".vo-card").first).to_contain_text("Синтетическое письмо 905")
        await expect(panel.locator(".vo-card").first).to_contain_text("Почта")
        await expect(panel).not_to_contain_text("BODY_SENTINEL")
        assert await browser.no_sideways_scroll(page)
        async with page.expect_request(re.compile(r"/console/api/.*905")):
            await panel.locator(".vo-card").first.click()

        fixtures["undecided"] = 9
        await office.locator("[data-vo-control=refresh]").click()
        await expect(panel).to_contain_text("Показаны последние 5 из 9")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [320, 1280])
async def test_virtual_office_shows_card_path_from_its_journal(served, chromium, width):
    fixtures = {"inbox_error": False, "record_requests": [], "scope_board": True}
    page, errors = await _open(chromium, served, width, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        kinds = [("created", "dispatcher"), ("claimed", "claude-duet"), ("heartbeat", "claude-duet"),
                 ("progress", "claude-duet"), ("claimed", "claude-duet"), ("blocked", "claude-duet"),
                 ("unblocked", "claude-duet"), ("qa_submitted", "claude-duet"), ("qa_passed", "office-qa")]
        # Сервер отдаёт время журнала без пояса, это UTC.
        journal = [{"id": n, "kind": kind, "agent": agent, "at": f"2026-12-23T10:{n:02}:00", "text": None, "data": None}
                   for n, (kind, agent) in enumerate(kinds, 1)]

        async def task(route):
            await route.fulfill(json={"events": journal, "questions": [], "actions": []})

        async def origin(route):
            await route.fulfill(json={"state": "ready", "channel": "Telegram", "at": "2026-12-23T09:58:00"})

        await page.route("**/console/api/tasks/main/FIXTURE-DUET", task)
        await page.route("**/console/api/tasks/main/FIXTURE-DUET/origin", origin)
        await office.locator("[data-vo-open=duet]").click()
        panel = office.locator("[data-vo-department-detail=duet]")
        card = panel.locator(".vo-card")
        await expect(card).to_have_count(1)
        await expect(panel.locator(".vo-path")).to_have_count(0)
        await card.click()
        await expect(card).to_have_attribute("aria-expanded", "true")
        # Продления и повторный приём не этапы; выкладки в журнале нет, поэтому она названа недостающей.
        await expect(panel.locator(".vo-path li b")).to_have_text(
            ["Входящее", "Поставлена", "Взята", "Заблокирована", "Разблокирована", "Сдана в ОТК", "ОТК принял"])
        await expect(panel.locator(".vo-path")).to_contain_text("нет записей: выкладка")
        await expect(panel.locator(".vo-path")).not_to_contain_text("Invalid Date")
        await expect(panel.locator(".vo-path li").first).to_contain_text("Telegram")
        # Ради канала и времени само сообщение не запрашивается.
        assert not [path for path in fixtures["record_requests"] if path.endswith(("/message", "/source"))]
        await expect(panel.locator(".vo-path li").last).to_contain_text("ОТК")
        assert await browser.no_sideways_scroll(page)
        await card.click()
        await expect(panel.locator(".vo-path")).to_have_count(0)
        await card.click()
        await panel.get_by_role("button", name="Открыть карточку").click()
        await page.wait_for_url("**/#task**FIXTURE-DUET**")
        assert not errors
    finally:
        await page.context.close()


async def test_virtual_office_discards_late_personal_response_after_work_switch(served, chromium):
    started, release, finished, work_inbox = (asyncio.Event() for _ in range(4))
    fixtures = {"inbox_error": False, "agents_started": started, "agents_release": release,
                "agents_finished": finished, "work_inbox": work_inbox, "record_requests": []}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        await asyncio.wait_for(started.wait(), timeout=10)
        await expect(page.locator("#vo-unified-dashboard")).to_be_visible()
        await expect(page.locator(".inbox-feed")).to_be_visible()
        await page.evaluate("""async () => (await import("/console/static/js/area.js")).saveArea("work")""")
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=10)
        await asyncio.wait_for(work_inbox.wait(), timeout=10)
        await expect(page.locator("#vo-unified-dashboard")).to_have_count(0)
        fixtures["record_requests"].clear()
        await page.evaluate("""async () => (await import("/console/static/js/store.js")).store.topic("inbox")""")
        assert "/console/api/inbox/feed" not in fixtures["record_requests"]
        await expect(office.locator(".vo-scope")).to_contain_text("Работа")
        await expect(office.locator("[data-vo-metric=inbox]")).to_have_attribute("data-state", "fresh")
        await expect(office.locator("[data-vo-room=dot]")).not_to_be_visible()
        await expect(office.locator(".vo-feed li")).to_have_count(0)
        await office.locator("[data-vo-zone=dispatch]").click()
        passport = office.locator("#vo-dept-detail")
        await expect(passport).to_be_visible()
        await expect(passport).to_contain_text("0")
        for marker in ("SYNTHETIC_PRIVATE_HOST", "SYNTHETIC_PRIVATE_MODEL"):
            await expect(office).not_to_contain_text(marker)
        await expect(passport.locator("[data-vo-control=passport]")).to_have_count(0)
        await page.keyboard.press("Escape")
        await office.locator(".vo-scope").click()
        await expect(office.locator(".vo-scope")).not_to_be_visible()
        await expect(page.locator("#vo-unified-dashboard .inbox-feed")).to_be_visible()
        assert not errors
    finally:
        release.set()
        await page.context.close()


async def _open_owner_tasks(office):
    await office.locator("[data-vo-open=owner]").click()
    await office.locator("[data-vo-dept-window=owner]").click()


async def _expect_work_tasks(task_view):
    await expect(task_view.get_by_label("Тип")).to_have_value("work")
    await expect(task_view.locator(".kcard[data-area=work]")).to_have_count(3)
    await expect(task_view.locator(".kcard[data-area=personal]")).to_have_count(0)
    await expect(task_view).to_contain_text("WORK_ROW_SENTINEL")
    await expect(task_view).not_to_contain_text("PERSONAL_ROW_SENTINEL")
    await expect(task_view.locator("[data-column=done] .count")).to_have_text("2")
    await expect(task_view).not_to_contain_text("98765")
    await expect(task_view.locator(".ksla")).not_to_be_visible()


async def test_virtual_office_reaims_existing_tasks_before_late_global_sla(served, chromium):
    started, release, finished = (asyncio.Event() for _ in range(3))
    fixtures = {"inbox_error": False, "scope_board": True, "sla_started": started,
                "sla_release": release, "sla_finished": finished}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        await _open_owner_tasks(office)
        task_view = browser.view(page, "tasks")
        await expect(task_view).to_contain_text("PERSONAL_ROW_SENTINEL")
        await expect(task_view.locator("[data-column=done] .count")).to_have_text("98765")
        await asyncio.wait_for(started.wait(), timeout=10)

        await page.evaluate("""async () => (await import("/console/static/js/area.js")).saveArea("work")""")
        await page.get_by_role("button", name="Рабочий стол", exact=True).click()
        await _open_owner_tasks(office)
        await _expect_work_tasks(task_view)
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=10)
        await _expect_work_tasks(task_view)
        await expect(task_view).not_to_contain_text("67%")
        assert not errors
    finally:
        release.set()
        await page.context.close()
