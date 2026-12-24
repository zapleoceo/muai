"""The desktop uses real Room transitions and opens the source card."""
from datetime import timedelta

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console.desktop_gantt import desktop_gantt
from playwright.async_api import expect
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.timeutil import utc_naive_now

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
            for kind, minutes in [("claimed", 60), ("review", 45), ("done", 30)]:
                db.add(Event(room="main", task_id=key, kind=kind, at=now - timedelta(minutes=minutes),
                             agent="codex", session="Acer", text="private body"))
    view = await desktop_gantt()
    lane, = view.items
    assert lane.task_id == "personal-task"
    assert [(bar.kind, bar.end - bar.start) for bar in lane.bars] == [
        ("held", timedelta(minutes=15)), ("review", timedelta(minutes=15)), ("plan", timedelta(hours=1))]
    assert view.end > view.now and "private body" not in view.model_dump_json()
    async with client(console_app()) as api:
        response = await api.get("/console/api/desktop/gantt", params={"period": "week"})
        assert response.status_code == 200
        assert response.json()["items"][0]["task_id"] == "personal-task"
        assert (await api.get("/console/api/desktop/gantt", params={"period": "invalid"})).status_code == 422


@pytest.mark.asyncio
async def test_gantt_layout_period_and_card(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        panel = page.get_by_role("region", name="Диаграмма Ганта")
        await expect(panel.get_by_text("Выкатить пульт")).to_be_visible()
        for label, period in [("Час", "hour"), ("30 дней", "month"), ("90 дней", "quarter"), ("Год", "year")]:
            async with page.expect_response("**/api/desktop/gantt?period=" + period):
                await panel.get_by_role("button", name=label, exact=True).click()
            await expect(panel.locator(".gantt-ticks time")).to_have_count(5)
            await expect(panel.get_by_role("button", name=label, exact=True)).to_have_attribute("aria-pressed", "true")
        sample = {
            "start":"2026-12-15T00:00:00Z", "now":"2026-12-20T00:00:00Z", "end":"2026-12-21T00:00:00Z",
            "items":[{"room":"main", "task_id":"T-held", "title":"Выкатить пульт", "status":"in_progress", "bars":[
                {"kind":"work", "label":"работа", "actor":"Acer",
                 "start":"2026-12-16T00:00:00Z", "end":"2026-12-19T00:00:00Z"},
                {"kind":"plan", "label":"план", "actor":"",
                 "start":"2026-12-19T00:00:00Z", "end":"2026-12-21T00:00:00Z"}]}]}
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
        legend = panel.get_by_role("group", name="Цвета интервалов")
        plan = legend.get_by_role("button", name="План", exact=True)
        activity = legend.get_by_role("button", name="Работа", exact=True)
        await plan.locator("i").click()
        await expect(plan).to_have_attribute("aria-pressed", "false")
        await expect(panel.locator(".gantt-bar[data-kind=plan]")).to_have_count(0)
        await expect(work).to_have_count(1)
        await activity.press("Space")
        await expect(panel.locator(".gantt-lane")).to_have_count(0)
        await expect(panel.get_by_text("Все интервалы скрыты.", exact=False)).to_be_visible()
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
    """Recorded work, a run that goes on, a card in hand and the unknown each have a name and a look."""
    page, errors = await browser.open_console(chromium, served, width)
    try:
        names = {"held": "На руках", "work": "Работа", "unknown": "Нет данных", "running": "Идёт, не завершён"}
        bars = [{"kind": kind, "label": name, "actor": "Acer", "start": f"2026-12-1{day}T00:00:00Z",
                 "end": f"2026-12-1{day + 1}T00:00:00Z"} for day, (kind, name) in enumerate(names.items(), 5)]
        sample = {"start": "2026-12-15T00:00:00Z", "now": "2026-12-19T00:00:00Z", "end": "2026-12-19T00:00:00Z",
                  "items": [{"room": "main", "task_id": "T-held", "title": "Выкатить пульт", "status": "in_progress", "bars": bars}]}
        await page.route("**/api/desktop/gantt?period=week", lambda route: route.fulfill(json=sample))
        panel = page.get_by_role("region", name="Диаграмма Ганта")
        await panel.get_by_role("button", name="7 дней").click()
        looks = set()
        for kind, name in names.items():
            await expect(panel.get_by_role("group", name="Цвета интервалов").get_by_role("button", name=name, exact=True)).to_be_visible()
            looks.add(await panel.locator(f".gantt-bar[data-kind={kind}]").evaluate(
                "el => { const s = getComputedStyle(el); return s.backgroundColor + s.backgroundImage; }"))
        assert len(looks) == len(names)
        assert await browser.no_sideways_scroll(page)
        await panel.scroll_into_view_if_needed()
        await browser.shot(page, f"gantt-kinds-{width}")
        assert errors == []
    finally:
        await page.context.close()
