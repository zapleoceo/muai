"""Виртуальный офис проверяется с настоящего рабочего стола и синтетическим журналом."""
from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
import test_console_browser as browser
from dashboard.console import session
from dashboard.console.pages import STATIC_VERSION
from financier_support import sql
from playwright.async_api import Error, expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


async def _open(chromium, served, width, fixtures, clock=None):
    context = await chromium.new_context(viewport={"width": width, "height": fixtures.get("height", 840)}, reduced_motion="no-preference")
    await context.add_cookies([{"name": session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    await context.route(re.compile(r"/console/api/studio/"), browser.studio_api)
    async def activities(route):
        at = datetime.now(UTC).isoformat()
        fixtures["activity_read"] = True
        prior = {"id": "synthetic-prior", "at": at, "kind": "handoff_accept", "label": "Передача",
                 "room": "main", "task_id": "T-held", "title": "Синтетическая карточка",
                 "offer_id": "offer-1", "source": {"agent": "dispatcher"}, "target": {"agent": "finance"}}
        items = [prior]
        if event := fixtures.get("new_event"):
            items.insert(0, {**prior, **event})
        for item in items:
            item.setdefault("public_route", {key: item[key] for key in ("room", "task_id", "title")})
        await route.fulfill(json={"generated_at": at, "broker": [], "items": items, "handoffs": items,
                                  "transfers": [item for item in items if item["kind"] == "handoff_accept"]})

    async def inbox(route):
        if fixtures["inbox_error"]:
            await route.fulfill(status=503, json={"detail": "Синтетический сбой"})
            if gate := fixtures.get("inbox_failed_response"):
                gate.set()
        else:
            await route.fulfill(json={"generated_at": datetime.now(UTC).isoformat(), "etag": "virtual-office-test",
                                      "items": fixtures.get("inbox_items", []), "next": None, "clarifications": [],
                                      "counts": {"undecided": fixtures.get("undecided", 0),
                                                 "pending_undecided": fixtures.get("pending_undecided", fixtures.get("undecided", 0)),
                                                 "waiting_decision": fixtures.get("waiting_decision", 0)},
                                      "undecided_more": fixtures.get("undecided_more", False),
                                      "owners": {}, "sources": [], "projects": [], "sla": {}})

    async def board(route):
        now = datetime.now(UTC)
        future = (now + timedelta(minutes=10)).isoformat()

        def card(room, key, area, title, holder, session_name, deadline, state="in_progress", *, shared=True):
            return {"room": room, "task_id": key, "area": area, "title": title, "state": state,
                    "public_route": {"room": room, "task_id": key, "title": title} if shared else None,
                    "created_at": now.isoformat(), "priority": 2, "asks_owner": False,
                    "holder": {"agent": holder, "session": session_name, "lease_until": deadline}}

        items = [
            card("main", "FIXTURE-SAME", "work", "WORK_ROW_SENTINEL", "office_executor", "fixture-codex", future),
            card("other-fixture", "FIXTURE-SAME", "personal", "PERSONAL_ROW_SENTINEL", "finance", "fixture-fin", future, shared=False),
            card("main", "FIXTURE-DELIVERY", "work", "VERA_DELIVERY_SENTINEL", "vera", None, future),
            # Держателя истёкшей аренды сервер не называет.
            {**card("main", "FIXTURE-EXPIRED", "work", "EXPIRED_ROLE_SENTINEL", None, None, None, "lease_expired"), "holder": None},
            card("main", "FIXTURE-DUET", "personal", "DUET_ROW_SENTINEL", "claude-duet", "fixture-duet", future, shared=False),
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
    await context.route(re.compile(r"/console/api/inbox(?:\?|$)"), inbox)
    for pattern, answer in fixtures.get("routes", {}).items():
        await context.route(pattern, answer)
    page = await context.new_page()
    if clock:
        await page.clock.install(time=clock)
        # Поток жив и молчит: без него экран сам читал бы доску целиком каждые десять секунд.
        await page.add_init_script("window.EventSource = class extends EventTarget { close() {} }")
    errors = []
    if "record_requests" in fixtures:
        page.on("request", lambda request: fixtures["record_requests"].append(urlsplit(request.url).path))
    page.on("pageerror", lambda error: errors.append(str(error)))
    await page.goto(f"{served}/console/", wait_until="domcontentloaded")
    return page, errors


def _station(office, name):
    return office.locator(f"[data-vo-station={name}]")


@pytest.mark.parametrize("width", [320, 390, 768, 1280])
async def test_virtual_office_desktop_navigation_and_empty_queue(served, chromium, width):
    release = asyncio.Event()
    page, errors = await _open(chromium, served, width, {"inbox_error": False, "financier_release": release})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office).to_be_visible()
        await expect(office.locator(".vo-wall, .vo-window")).to_have_count(0)
        assert await office.locator(".vo-scene").evaluate("""el => {
          const first = el.querySelector('[data-zone="in"]').getBoundingClientRect();
          return first.top - el.getBoundingClientRect().top < 24;
        }""")
        await expect(_station(office, "in").locator("strong")).to_have_text("0")
        await expect(_station(office, "in")).to_contain_text("всё разобрано")
        plaque = _station(office, "pm").locator(".vo-plaque")
        await expect(plaque.locator("b")).to_have_text("Координация")
        await expect(plaque.locator("strong")).to_have_text(re.compile(r"^(\d+|—)$"))
        assert await plaque.evaluate("""el => {
          const label = el.querySelector('b'), count = el.querySelector('strong');
          const range = document.createRange();
          range.selectNodeContents(label);
          const station = el.closest('.vo-station').getBoundingClientRect();
          return range.getClientRects().length === 1 && [label, count].every(node => {
            const rect = node.getBoundingClientRect();
            return rect.left >= station.left - 1 && rect.right <= station.right + 1;
          });
        }""")
        release.set()
        await expect(office.locator(".vo-sheet, [data-arrived]")).to_have_count(0)
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"virtual-office-{width}")

        dispatcher = _station(office, "dispatch")
        await dispatcher.click()
        panel = office.locator("#vo-dept-detail")
        await expect(panel).to_be_visible()
        await expect(panel.locator(".vo-facts")).not_to_contain_text(re.compile("null|undefined"))
        await expect(page.locator("dialog[aria-label='Паспорт роли']")).to_have_count(0)
        await page.keyboard.press("Escape")
        await expect(panel).not_to_be_visible()
        await expect(dispatcher).to_be_focused()
        collapse = office.locator("[data-vo-control=collapse]")
        await collapse.click()
        await expect(office.locator("#vo-content")).not_to_be_visible()
        await collapse.click()
        await expect(office.locator("#vo-content")).to_be_visible()

        await _station(office, "in").click()
        await office.locator("[data-vo-dept-window=in]").click()
        await page.wait_for_url("**/#inbox")
        await expect(browser.view(page, "inbox")).to_be_visible()
        await page.get_by_role("button", name="Рабочий стол", exact=True).click()
        await office.locator("[data-vo-metric=total]").click()
        await office.locator("[data-vo-dept-window=total]").click()
        await page.wait_for_url("**/#tasks")
        await expect(browser.view(page, "tasks")).to_be_visible()

        await page.get_by_role("button", name="Рабочий стол", exact=True).click()
        await page.evaluate("""() => {
          const scroll = Element.prototype.scrollIntoView;
          Element.prototype.scrollIntoView = function (options) {
            if (this.matches(".board > .kcol")) {
              document.documentElement.dataset.stationColumn = this.dataset.column;
            }
            return scroll.call(this, options);
          };
        }""")
        await _station(office, "check").click()
        await office.locator("[data-vo-dept-window=check]").click()
        await expect(page.locator("html")).to_have_attribute("data-station-column", "check")
        assert not errors
    finally:
        release.set()
        await page.context.close()


async def test_virtual_office_shows_zero_only_from_a_fresh_answer(served, chromium):
    fixtures = {"inbox_error": True, "inbox_failed_response": asyncio.Event()}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        entry = _station(office, "in")
        refresh = office.locator("[data-vo-control=refresh]")
        await asyncio.wait_for(fixtures["inbox_failed_response"].wait(), timeout=10)
        await expect(entry).to_have_attribute("data-state", "unknown")
        await expect(entry.locator("strong")).to_have_text("—")

        fixtures["inbox_error"] = False
        await refresh.click()
        await expect(entry).to_have_attribute("data-state", "free")
        await expect(entry.locator("strong")).to_have_text("0")

        fixtures["inbox_error"] = True
        await refresh.click()
        await expect(entry).to_have_attribute("data-state", "unknown")
        await expect(entry.locator("strong")).to_have_text("—")
        assert not errors
    finally:
        await page.context.close()


async def test_virtual_office_moves_only_on_a_new_journal_entry(served, chromium):
    fixtures = {"inbox_error": False, "scope_board": True}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        refresh = office.locator("[data-vo-control=refresh]")
        news = office.locator(".vo-news")
        # История и тот же ответ второй раз движения не дают.
        await expect(office).to_have_attribute("data-activity-state", "fresh")
        await expect(office.locator(".vo-feed")).to_have_count(0)
        await expect(office.locator(".vo-hall .vo-person").first).to_be_visible()
        await refresh.click()
        await expect(refresh).to_be_enabled()
        await expect(news).to_have_text("")
        await expect(office.locator(".vo-sheet, [data-arrived]")).to_have_count(0)

        fixtures["new_event"] = {"id": "synthetic-question", "kind": "question", "label": "Вопрос агенту",
                                 "source": {"agent": "claude-duet", "session": "fixture-duet"}, "target": {"agent": "finance"}}
        await refresh.click()
        await expect(news).to_contain_text("Claude задал вопрос Финансисту: «")
        await expect(office.locator(".vo-sheet[data-talk]")).to_have_count(1)
        await expect(office.locator("[data-seat=finance][data-arrived]")).to_have_count(1)
        await expect(office.locator(".vo-sheet, [data-arrived]")).to_have_count(0)

        # Закрытая карточка уходит с доски, её завершение видно по журналу.
        fixtures["closed_task"] = "FIXTURE-DUET"
        fixtures["new_event"] = {"id": "synthetic-done", "kind": "done", "label": "Задача выполнена", "title": "Готовая работа",
                                 "task_id": "FIXTURE-DUET", "source": {"agent": "finance"}, "target": None}
        await refresh.click()
        await expect(office.locator("[data-seat=done][data-arrived]")).to_have_count(1)
        await expect(news).to_contain_text("Финансист закончил задачу: «Готовая работа»")
        await expect(office.locator("[data-vo-metric=total] strong")).to_have_text("4")
        assert not errors
    finally:
        await page.context.close()


async def test_an_extended_lease_never_looks_like_a_move(served, chromium):
    """Продление аренды событием доски не считается. Соседняя карточка меняется каждые 12 секунд и чтение доски не откладывает."""
    start, tick, reads, freed = datetime.now(UTC), {"s": 0}, [], []

    def now():
        return start + timedelta(seconds=tick["s"])

    def near():
        """Доска целиком и изменения отдают одно название, иначе исход зависит от того, чей ответ пришёл позже."""
        return f"Соседняя, правка {tick['s']}"

    def card(key, session_name, title):
        return {"room": "main", "task_id": key, "area": "personal", "title": title, "state": "in_progress", "state_label": "",
                "created_at": start.isoformat(), "priority": 2, "asks_owner": False,
                "holder": {"agent": "claude", "session": session_name, "lease_until": (now() + timedelta(seconds=40)).isoformat()}}

    def answer(items):
        return {"generated_at": now().isoformat(), "items": items, "removed": [], "cursor": tick["s"], "completed_count": 0,
                "done_day": {}, "done_projects": {}}

    async def board(route):
        reads.append(tick["s"])
        kept = card("LEASED", "Тихий", "Долгая работа")
        await route.fulfill(json=answer([{**kept, "holder": None} if freed else kept, card("NEAR", "Сосед", near())]))

    async def changes(route):
        await route.fulfill(json=answer([card("NEAR", "Сосед", near())]))

    routes = {"**/console/api/queue/board": board, re.compile(r"/console/api/queue/changes(?:\?|$)"): changes}
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes}, clock=start)
    try:
        office = page.locator("#launcher .vo-office")
        desk = office.locator(".vo-person", has_text="Долгая работа")
        await expect(desk).to_have_count(1)
        first = len(reads)
        for step in range(1, 9):
            tick["s"] = 12 * step
            await page.clock.run_for(12_000)
            await page.evaluate(f"n => import('/console/static/{STATIC_VERSION}/js/store.js').then(m => m.store.topic('tasks', n))", tick["s"])
            await expect(office.locator(".vo-person", has_text=f"Соседняя, правка {tick['s']}")).to_have_count(1)
            await expect(desk).to_have_count(1)
            await expect(office.locator(".vo-news")).to_have_text("")
            await expect(office.locator(".vo-sheet")).to_have_count(0)
        # Доска прочитана целиком по своему времени, хотя соседняя менялась всё это время.
        assert any(at >= 48 for at in reads[first:])

        # Аренда действительно кончилась: об этом сказал сервер.
        freed.append(True)
        await office.locator("[data-vo-control=refresh]").click()
        await expect(office.locator(".vo-news")).to_contain_text("«Долгая работа»: ")
        await expect(desk).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()


async def test_a_slow_inbox_holds_nobody_else(served, chromium):
    gate, reads = asyncio.Event(), {"inbox": 0, "agents": 0}

    async def inbox(route):
        reads["inbox"] += 1
        await gate.wait()
        await route.fulfill(json={"etag": "e", "items": [], "next": None, "clarifications": [], "counts": {"undecided": 4, "pending_undecided": 4, "waiting_decision": 0},
                                  "owners": {}, "sources": [], "projects": [], "sla": {}})

    async def agents(route):
        reads["agents"] += 1
        await route.continue_()

    routes = {re.compile(r"/console/api/inbox(?:\?|$)"): inbox, "**/console/api/agents*": agents}
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "scope_board": True, "routes": routes})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(_station(office, "queue").locator("strong")).to_have_text("2")
        await expect(office.locator(".vo-hall:not([aria-busy])")).to_have_count(1)
        await expect(_station(office, "in")).to_have_attribute("data-state", "loading")
        before = reads["agents"]
        await office.locator("[data-vo-control=refresh]").click()
        for _ in range(50):
            if reads["agents"] > before:
                break
            await page.wait_for_timeout(100)
        assert reads["agents"] > before
        gate.set()
        await expect(_station(office, "in").locator("strong")).to_have_text("4")
        assert not errors
    finally:
        gate.set()
        await page.context.close()


async def test_reduced_motion_marks_the_place_without_a_flight(served, chromium):
    fixtures = {"inbox_error": False, "scope_board": True}
    page, errors = await _open(chromium, served, 1280, fixtures)
    try:
        await page.emulate_media(reduced_motion="reduce")
        office = page.locator("#launcher .vo-office")
        await expect(office).to_have_attribute("data-activity-state", "fresh")
        await expect(office.locator(".vo-feed")).to_have_count(0)
        fixtures["new_event"] = {"id": "synthetic-offer", "kind": "offer_sent", "label": "Задача предложена исполнителю",
                                 "offer_id": "offer-2"}
        await office.locator("[data-vo-control=refresh]").click()
        await expect(office.locator("[data-seat=finance][data-arrived]")).to_have_count(1)
        await expect(office.locator(".vo-sheet")).to_have_count(0)
        await expect(office.locator(".vo-news")).to_contain_text("Диспетчер предложил задачу Финансисту")
        assert not errors
    finally:
        await page.context.close()


async def test_every_open_card_stands_in_one_place(served, chromium, sqlite_db):
    """Аренда исполнителя — у его стола; просроченная и доставка Верой, которую никто не взял, — в очереди.

    С журналом прогонов у Финансиста стоит число входящих, без него — его карточки."""
    await sql(sqlite_db, "DROP TABLE financier_runs")
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "scope_board": True})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator("[data-vo-metric=total] strong")).to_have_text("5")
        for name, number in (("finance", "1"), ("vera", "0"), ("pm", "0"), ("queue", "2"), ("check", "0"), ("release", "0")):
            await expect(_station(office, name).locator("strong")).to_have_text(number)
        await expect(office.locator(".vo-hall h3 strong")).to_have_text("2")
        await expect(office.locator(".vo-person", has_text="DUET_ROW_SENTINEL").locator(".vo-person-doing")).to_have_text("DUET_ROW_SENTINEL")
        await _station(office, "queue").click()
        panel = office.locator("#vo-dept-detail")
        await expect(panel.locator(".vo-card")).to_have_count(2)
        await expect(panel).to_contain_text("EXPIRED_ROLE_SENTINEL")
        await expect(panel).to_contain_text("VERA_DELIVERY_SENTINEL")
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

        await _station(office, "done").click()
        panel = office.locator("[data-vo-department-detail=done]")
        cards = panel.locator(".vo-card")
        await expect(cards).to_have_count(8)
        await expect(panel.get_by_label("Найти карточку")).to_have_value("")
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
        await _station(office, "done").click()
        await _station(office, "done").click()
        await expect(panel).to_contain_text("Показаны последние 40 из 130")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [320, 1280])
async def test_virtual_office_inbox_number_opens_the_same_messages(served, chromium, width):
    def message(number):
        return {"id": f"{number:019}", "event_number": str(number), "title": f"Синтетическое письмо {number}",
                "text": "BODY_SENTINEL", "source": "gmail", "at": "2026-12-23T10:00:00Z",
                "undecided_kind": "pending"}

    fixtures = {"inbox_error": False, "undecided": 5, "inbox_items": [message(n) for n in range(905, 900, -1)]}
    page, errors = await _open(chromium, served, width, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        await expect(_station(office, "in").locator("strong")).to_have_text("5")
        await _station(office, "in").click()
        panel = office.locator("[data-vo-department-detail=in]")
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
        await office.locator(".vo-person", has_text="DUET_ROW_SENTINEL").click()
        panel = office.locator("#vo-dept-detail")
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

@pytest.mark.parametrize("width", [320, 1280])
async def test_classified_waits_do_not_look_like_an_incoming_queue(served, chromium, width):
    fixtures = {"inbox_error": False, "undecided": 11, "pending_undecided": 0, "waiting_decision": 11,
                "inbox_items": [{"event_number": str(n), "title": f"Решение {n}", "source": "gmail",
                                 "undecided_kind": "waiting"} for n in range(1, 12)]}
    page, errors = await _open(chromium, served, width, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        station = _station(office, "in")
        await expect(station.locator("strong").first).to_have_text("0")
        await expect(station).to_contain_text("Ждут решения: 11")
        await station.click()
        panel = office.locator("[data-vo-department-detail=in]")
        await expect(panel.locator(".vo-card")).to_have_count(8)
        await panel.get_by_role("button", name="Показать ещё 3 из 3").click()
        await expect(panel.locator(".vo-card")).to_have_count(11)
        await expect(panel.locator(".vo-card").first).to_contain_text("Ждёт решения")
        await expect(panel.locator(".vo-card").last).to_contain_text("Ждёт решения")
        assert not errors
    finally:
        await page.context.close()
