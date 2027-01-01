"""The desktop uses real Room transitions and opens the source card."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console.desktop_gantt import desktop_gantt
from dashboard.console.gantt_marks import marks_of
from playwright.async_api import expect
from vera_shared.db.models import UsageLogRow
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.timeutil import utc_naive_now
from view_hold import hold_in_view

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
async def test_gantt_uses_intervals_and_plan(sqlite_db):
    now = utc_naive_now()
    async with sqlite_db() as db:
        for key in ("personal-task", "SIN-123", "without-history"):
            db.add(Task(room="main", task_id=key, title=key, created_by="codex", status="open",
                        created_at=now, updated_at=now,
                        plan_start=now if key == "personal-task" else None,
                        plan_end=now + timedelta(hours=1) if key == "personal-task" else None))
        await db.flush()
        for key in ("personal-task", "SIN-123"):
            events = [("claimed", 60), ("review", 45), ("done", 30)]
            if key == "personal-task":
                events.insert(1, ("progress", 55))
            for kind, minutes in events:
                db.add(Event(room="main", task_id=key, kind=kind, at=now - timedelta(minutes=minutes),
                             agent="codex", session="Acer", text="private body"))
    view = await desktop_gantt()
    lane, empty = view.items
    assert lane.task_id == "personal-task"
    assert lane.task_number and empty.task_id == "without-history"
    assert not empty.bars and not empty.marks and empty.task_number is None
    assert [(bar.kind, bar.end - bar.start) for bar in lane.bars] == [
        ("held", timedelta(minutes=15)), ("review", timedelta(minutes=15)), ("plan", timedelta(hours=1))]
    assert [(bar.label, bar.agent, bar.session) for bar in lane.bars[:2]] == [
        ("держал задачу, время работы не измерено", "codex", "Acer"), ("ждал проверки", "codex", "Acer")]
    assert [(mark.kind, mark.label, mark.count) for mark in lane.marks] == [
        ("take", "взял задачу", 1), ("note", "написал о ходе работы", 1),
        ("check", "отдал на проверку", 1), ("done", "закончил задачу", 1)]
    # события рабочей карточки стоят отдельной строкой без её названия
    assert [mark.label for mark in view.loose] == [
        "взял задачу (рабочая задача)", "отдал на проверку (рабочая задача)", "закончил задачу (рабочая задача)"]
    assert "SIN-123" not in view.model_dump_json()
    assert view.end > view.now and "private body" not in view.model_dump_json()
    async with client(console_app()) as api:
        response = await api.get("/console/api/desktop/gantt", params={"period": "week"})
        assert response.status_code == 200
        assert response.json()["items"][0]["task_id"] == "personal-task"
        assert (await api.get("/console/api/desktop/gantt", params={"period": "invalid"})).status_code == 422
    async with sqlite_db() as db:
        start = now - timedelta(minutes=10)
        db.add(Task(room="main", task_id="active-personal-task", title="active-personal-task", created_by="codex",
                    status="in_progress", created_at=start, updated_at=now, lease_until=now + timedelta(hours=1)))
        await db.flush()
        for kind, at in [("claimed", start), ("progress", now - timedelta(minutes=5))]:
            db.add(Event(room="main", task_id="active-personal-task", kind=kind, at=at, agent="codex", session="Acer"))
    active = await desktop_gantt()
    lane = next(item for item in active.items if item.task_id == "active-personal-task")
    assert [(bar.kind, bar.label, bar.start, bar.end) for bar in lane.bars] == [
        ("held", "держит задачу, время работы не измерено", start, active.now)]
    assert [(mark.kind, mark.label) for mark in lane.marks] == [
        ("take", "взял задачу"), ("note", "написал о ходе работы")]


@pytest.mark.asyncio
async def test_active_wait_reason_and_public_number_are_kept(sqlite_db):
    now = utc_naive_now()
    began = now - timedelta(hours=2)
    until = now + timedelta(hours=1)
    reason = "Ждём окно оператора"
    async with sqlite_db() as db:
        db.add(Task(room="main", task_id="waiting-card", title="Выкладка", created_by="codex",
                    status="in_progress", created_at=began, updated_at=began,
                    lease_until=until, waiting_until=until, waiting_reason=reason))
        await db.flush()
        started = Event(room="main", task_id="waiting-card", kind="claimed", at=began, agent="codex")
        db.add(started)
        await db.flush()
        number = started.id
        db.add(Event(room="main", task_id="waiting-card", kind="waiting", at=began + timedelta(minutes=5),
                     agent="codex", text=reason, data={"until_seconds": 10800}))
    lane, = (await desktop_gantt("hour")).items
    wait, = lane.bars
    assert (lane.task_number, lane.waiting_until, lane.reason) == (number, until, reason)
    assert (wait.kind, wait.reason) == ("waiting", reason)


@pytest.mark.asyncio
async def test_gantt_layout_period_and_card(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        panel = page.get_by_role("region", name="Диаграмма Ганта")
        await hold_in_view(panel)
        await expect(panel.get_by_text("Выкатить пульт")).to_be_visible()
        for label, period in [("Час", "hour"), ("30 дней", "month"), ("90 дней", "quarter"), ("Год", "year")]:
            async with page.expect_response("**/api/desktop/gantt?period=" + period):
                await panel.get_by_role("button", name=label, exact=True).click()
            await expect(panel.locator(".gantt-ticks time")).to_have_count(5)
            await expect(panel.get_by_role("button", name=label, exact=True)).to_have_attribute("aria-pressed", "true")
        sample = {
            "start":"2026-12-15T00:00:00Z", "now":"2026-12-20T00:00:00Z", "end":"2026-12-21T00:00:00Z",
            "loose":[], "items":[{"room":"main", "task_id":"T-held", "title":"Выкатить пульт", "status":"in_progress", "marks":[], "bars":[
                {"kind":"work", "label":"делал", "agent":"claude", "session":"acer-finance",
                 "start":"2026-12-16T00:00:00Z", "end":"2026-12-19T00:00:00Z"},
                {"kind":"plan", "label":"план", "agent":"", "session":None,
                 "start":"2026-12-19T00:00:00Z", "end":"2026-12-21T00:00:00Z"}]}]}
        await page.route("**/api/names", lambda route: route.fulfill(
            json={"claude": "Claude", "claude/acer-finance": "Claude, Acer: Финансы"}))
        await page.reload()
        await page.route("**/api/desktop/gantt?period=week", lambda route: route.fulfill(
            json={**sample, "next_offset": 24}))
        await page.route("**/api/desktop/gantt?period=week&offset=24", lambda route: route.fulfill(
            json={**sample, "items": [{**sample["items"][0], "title": "Ранняя задача", "task_id": "older"}]}))
        await panel.get_by_role("button", name="7 дней").click()
        await expect(panel.get_by_role("button", name="7 дней")).to_have_attribute("aria-pressed", "true")
        await expect(panel.locator(".gantt-bar[data-kind=plan]")).to_have_count(1)
        work = panel.locator(".gantt-bar[data-kind=work]")
        ratio = await work.evaluate("el => el.getBoundingClientRect().width / el.parentNode.clientWidth")
        assert ratio == pytest.approx(0.5, abs=0.01)
        for width in (1280, 768, 375):
            await page.set_viewport_size({"width": width, "height": 820})
            assert await panel.evaluate("""el => [el, ...el.querySelectorAll('.gantt-track,.gantt-rows,.gantt-period,header')].every(
                item => item.scrollWidth <= item.clientWidth + 1)""")
            await browser.shot(page, f"gantt-{width}")
        lane = panel.locator(".gantt-lane")
        await expect(lane.locator(".executor-pill b")).to_have_text("Claude, Acer: Финансы")
        tip = page.locator(".gantt-tip")
        await work.hover()
        await expect(tip).to_contain_text("Claude, Acer: Финансы: делал, с")
        await browser.shot(page, "gantt-tip-375")
        await panel.get_by_role("heading", name="Журнал Офиса").hover()
        await expect(tip).to_have_count(0)
        await lane.locator(".gantt-track").focus()
        await page.keyboard.press("ArrowLeft")
        await expect(tip).to_contain_text("делал")
        await page.keyboard.press("ArrowRight")
        await expect(tip).to_contain_text("по плану")
        await page.keyboard.press("Escape")
        await expect(tip).to_have_count(0)
        legend = panel.get_by_role("group", name="Полосы и отметки")
        plan = legend.get_by_role("button", name="План", exact=True)
        activity = legend.get_by_role("button", name="Делает", exact=True)
        await plan.locator("i").click()
        await expect(plan).to_have_attribute("aria-pressed", "false")
        await expect(panel.locator(".gantt-bar[data-kind=plan]")).to_have_count(0)
        await expect(work).to_have_count(1)
        await activity.press("Space")
        await expect(panel.locator(".gantt-lane")).to_have_count(0)
        await expect(panel.get_by_text("Всё скрыто.", exact=False)).to_be_visible()
        await expect(activity).to_be_focused()
        await activity.press("Enter")
        await expect(work).to_have_count(1)
        await panel.get_by_role("button", name="Час", exact=True).click()
        await panel.get_by_role("button", name="7 дней", exact=True).click()
        await expect(plan).to_have_attribute("aria-pressed", "false")
        await panel.get_by_role("button", name="Более ранние задачи").click()
        await expect(panel.get_by_text("Ранняя задача")).to_be_visible()
        await expect(plan).to_have_attribute("aria-pressed", "false")
        await expect(panel.locator(".gantt-bar[data-kind=plan]")).to_have_count(0)
        await plan.click()
        await expect(panel.locator(".gantt-bar[data-kind=plan]")).to_have_count(1)
        await panel.get_by_role("button", name="Более новые задачи").click()
        await panel.get_by_role("button", name="Выкатить пульт", exact=False).click()
        await expect(browser.window(page, "office").locator('[data-card="task:main:T-held"]')).to_be_visible()
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_visual_journal_shows_blocked_completed_and_unrecorded_cards(served, chromium, width):
    async with await chromium.new_context(viewport={"width": width, "height": 820}, has_touch=width == 375) as context:
        await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(), "url": served}])
        await context.route("**/console/api/studio/**", browser.studio_api)
        page = await context.new_page()
        errors = browser.errors_of(page)
        unavailable = []
        page.on("response", lambda response: unavailable.append(response.url) if response.status >= 500 else None)
        start, middle, now = "2026-12-15T00:00:00Z", "2026-12-15T08:00:00Z", "2026-12-15T12:00:00Z"
        bar = {"start": middle, "end": now, "kind": "blocked", "label": "ждёт ответа или помощи",
               "agent": "codex", "reason": "Нужно окно оператора"}
        sample = {"start": start, "now": now, "end": now, "items": [], "loose": []}
        cards = [{"room": "main", "task_id": key, "task_number": number, "title": title, "status": status,
                  "bars": bars, "marks": []} for key, number, title, status, bars in [
                      ("stuck", 291, "Выкладка", "blocked", [bar]),
                      ("finished", 292, "Отчёт", "done", [{**bar, "kind": "work", "label": "делал", "reason": None}]),
                      ("new", 293, "Новая задача", "open", []),
                  ]]
        await page.route("**/api/desktop/gantt?period=day", lambda route: route.fulfill(json=sample))
        await page.route("**/api/desktop/gantt?period=week", lambda route: route.fulfill(json={**sample, "items": cards}))
        await page.goto(f"{served}/console/#summary")
        widget = page.get_by_role("region", name="Диаграмма Ганта")
        await hold_in_view(widget)
        await expect(widget.get_by_text("За этот период ничего не записано.")).to_be_visible()
        await widget.get_by_role("button", name="7 дней").click()
        stuck = widget.locator(".gantt-lane", has_text="№291")
        await expect(stuck.locator('[data-state="blocked"]')).to_have_text("Нужна помощь · 4\u00a0ч")
        await expect(widget.locator(".gantt-lane", has_text="№292").locator('[data-state="work"]')).to_have_text("Завершена")
        await expect(widget.locator(".gantt-lane", has_text="№293").get_by_text("Нет отметок за период")).to_be_visible()
        assert await stuck.locator(".gantt-now").count() == 1
        await browser.scroll_to(page, ".desk-gantt")  # подсказка закрывается, если строка уехала из-под курсора
        marker = stuck.locator(".gantt-bar")
        if width == 375:
            await marker.tap()
        else:
            await marker.hover()
        tip = page.locator(".gantt-tip")
        await expect(tip).to_contain_text("№291 · Выкладка")
        await expect(tip).to_contain_text("Нужно окно оператора")
        await expect(tip).to_contain_text("ждёт ответа или помощи")
        assert not errors, unavailable


@pytest.mark.asyncio
async def test_gantt_history_windows_and_paging(sqlite_db):
    now = utc_naive_now()
    async with sqlite_db() as db:
        for index in range(26):
            at = now - timedelta(days=200 + index)
            db.add(Task(room="main", task_id=f"past-{index}", title="old", created_by="codex",
                        status="done", created_at=at, updated_at=at + timedelta(hours=1),
                        plan_start=at, plan_end=at + timedelta(hours=1)))
    for period, hours in [("hour", 1), ("day", 24), ("week", 168), ("month", 720), ("quarter", 2160)]:
        view = await desktop_gantt(period)
        assert view.now - view.start == timedelta(hours=hours)
        assert not view.items
    year = await desktop_gantt("year")
    assert year.now - year.start == timedelta(days=365)
    assert len(year.items) == 24 and year.next_offset == 24
    rest = await desktop_gantt("year", year.next_offset)
    assert [lane.task_id for lane in rest.items] == ["past-24", "past-25"]
    assert rest.next_offset is None
    async with client(console_app()) as api:
        assert (await api.get("/console/api/desktop/gantt?period=year&offset=-1")).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_work_and_holding_look_different(served, chromium, width):
    """Каждая строка легенды выглядит по-своему, а близкие состояния сведены в одну."""
    page, errors = await browser.open_console(chromium, served, width)
    try:
        names = {"work": "Делает", "held": "Держит", "waiting": "Ждёт", "blocked": "Нужна помощь", "paused": "Перерыв", "unknown": "Нет сведений"}
        kinds = [*names, "running", "reserved", "review"]
        bars = [{"kind": kind, "label": kind, "agent": "claude", "session": "acer-finance", "start": f"2026-12-15T{hour:02}:00:00Z",
                 "end": f"2026-12-15T{hour + 1:02}:00:00Z"} for hour, kind in enumerate(kinds)]
        sample = {"start": "2026-12-15T00:00:00Z", "now": "2026-12-15T09:00:00Z", "end": "2026-12-15T09:00:00Z",
                  "items": [{"room": "main", "task_id": "T-held", "title": "Выкатить пульт", "status": "in_progress", "bars": bars, "marks": []}], "loose": []}
        await page.route("**/api/desktop/gantt?period=week", lambda route: route.fulfill(json=sample))
        panel = page.get_by_role("region", name="Диаграмма Ганта")
        await panel.get_by_role("button", name="7 дней").click()
        await expect(panel.get_by_role("group", name="Полосы и отметки").get_by_role("button")).to_have_text(list(names.values()))
        looks = {await panel.locator(f".gantt-bar[data-kind={kind}]").first.evaluate(
            "el => { const s = getComputedStyle(el); return s.background + s.height + s.boxShadow; }") for kind in names}
        assert len(looks) == len(names)
        await expect(panel.locator(".gantt-bar[data-kind=waiting]")).to_have_count(2)
        assert await browser.no_sideways_scroll(page)
        await panel.scroll_into_view_if_needed()
        await browser.shot(page, f"gantt-kinds-{width}")
        assert errors == []
    finally:
        await page.context.close()


def test_repeated_events_become_one_mark_with_a_count():
    start = datetime(2026, 12, 25)
    events = [SimpleNamespace(kind=kind, at=start + timedelta(minutes=minute), agent=agent, session=None)
              for kind, minute, agent in [("progress", 1, "codex"), ("progress", 2, "codex"), ("heartbeat", 3, "codex"),
                                          ("progress", 4, "dot"), ("progress", 90, "dot"), ("done", 2000, "dot")]]
    marks = marks_of(events, start, start + timedelta(days=1))
    assert [(m.agent, m.count, m.until - m.at) for m in marks] == [
        ("codex", 2, timedelta(minutes=1)), ("dot", 1, timedelta()), ("dot", 1, timedelta())]


@pytest.mark.asyncio
async def test_requests_without_a_card_stay_on_the_chart(sqlite_db):
    now = utc_naive_now()
    async with sqlite_db() as db:
        for tool, minutes, success in [("finance", 2, True), ("finance", 1, True), ("pm", 3, False), ("unknown", 1, True), ("finance", 3000, True)]:
            db.add(UsageLogRow(provider="broker", model="test", capability="chat", success=success,
                               created_at=now - timedelta(minutes=minutes), meter={"agent": tool}))
    view = await desktop_gantt()
    found = {(mark.kind, mark.label): 0 for mark in view.loose}
    for mark in view.loose:
        found[mark.kind, mark.label] += mark.count
    assert found == {("note", "Финансист: ответ готов"): 2, ("ask", "Менеджер проекта: ошибка запроса"): 1}
    assert not view.items


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_close_events_merge_into_one_mark_that_opens(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    try:
        def mark(kind, label, minute, count=1):
            at = f"2026-12-15T{minute // 60:02}:{minute % 60:02}:00Z"
            return {"at": at, "until": at, "kind": kind, "label": label, "agent": "dot", "session": None, "count": count}

        marks = [mark("take", "взял задачу", 60), mark("note", "написал о ходе работы", 700, 3), mark("ask", "задал вопрос", 702),
                 mark("done", "закончил задачу", 1300)]
        sample = {"start": "2026-12-15T00:00:00Z", "now": "2026-12-16T00:00:00Z", "end": "2026-12-16T00:00:00Z",
                  "loose": [mark("note", "Финансист: ответ готов", 100, 12)],
                  "items": [{"room": "main", "task_id": "T-held", "title": "Выкатить пульт", "status": "done", "bars": [], "marks": marks}]}
        await page.route("**/api/desktop/gantt?period=week", lambda route: route.fulfill(json=sample))
        panel = page.get_by_role("region", name="Диаграмма Ганта")
        await panel.get_by_role("button", name="7 дней").click()
        lane, loose = panel.locator(".gantt-lane").first, panel.locator(".gantt-lane").nth(1)
        await expect(lane.locator(".gantt-mark")).to_have_count(3)
        await expect(lane.locator(".executor-pill b")).to_have_text("Дот")
        group = lane.locator('.gantt-mark[data-kind="ask"]')
        await expect(group).to_have_text("4")
        # Виджеты выше ещё загружаются и сдвигают диаграмму из-под указателя, тогда подсказка гаснет по праву.
        await panel.evaluate("""async el => {
          const top = () => el.getBoundingClientRect().top;
          for (let was = NaN, same = 0; same < 10; await new Promise(done => setTimeout(done, 50)))
            [same, was] = top() === was ? [same + 1, was] : [0, top()];
        }""")
        await group.click()
        tip = page.locator(".gantt-tip")
        await expect(tip).to_contain_text("Событий: 4")
        await expect(tip).to_contain_text("Дот: написал о ходе работы ×3")
        await expect(tip).to_contain_text("Дот: задал вопрос")
        await browser.shot(page, f"gantt-events-{width}")
        await expect(loose).to_contain_text("Без задачи")
        await expect(loose.locator(".gantt-mark")).to_have_text("12")
        await expect(page.get_by_text("События агентов")).to_have_count(0)
        await panel.get_by_role("group", name="Полосы и отметки").get_by_role("button", name="Сообщение").click()
        await expect(loose).to_have_count(0)
        await expect(group).to_have_count(1)
        assert await browser.no_sideways_scroll(page)
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_wide_marks_do_not_touch(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    try:
        start = datetime(2026, 12, 15)
        marks = [{"at": f"{start + timedelta(minutes=15 * n):%Y-%m-%dT%H:%M:%S}Z", "until": f"{start + timedelta(minutes=15 * n):%Y-%m-%dT%H:%M:%S}Z",
                  "kind": "note", "label": "написал", "agent": "dot", "session": None, "count": 188} for n in range(97)]
        sample = {"start": "2026-12-15T00:00:00Z", "now": "2026-12-16T00:00:00Z", "end": "2026-12-16T00:00:00Z", "items": [], "loose": marks}
        await page.route("**/api/desktop/gantt?period=week", lambda route: route.fulfill(json=sample))
        panel = page.get_by_role("region", name="Диаграмма Ганта")
        await panel.get_by_role("button", name="7 дней").click()
        await expect(panel.get_by_text("Без задачи")).to_be_visible()
        gaps = await panel.evaluate("""el => {
          const track = el.querySelector('.gantt-track').getBoundingClientRect();
          const boxes = [...el.querySelectorAll('.gantt-mark')].map(n => n.getBoundingClientRect());
          return [boxes[0].left - track.left, track.right - boxes.at(-1).right, ...boxes.slice(1).map((b, i) => b.left - boxes[i].right)];
        }""")
        assert len(gaps) > 6 and min(gaps[:2]) >= -0.5 and min(gaps[2:]) >= 2, gaps
        await panel.scroll_into_view_if_needed()
        await browser.shot(page, f"gantt-wide-{width}")
        assert errors == []
    finally:
        await page.context.close()
