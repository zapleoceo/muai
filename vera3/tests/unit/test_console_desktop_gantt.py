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
        ("work", timedelta(minutes=15)), ("review", timedelta(minutes=15)), ("plan", timedelta(hours=1))]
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
        await page.route("**/api/desktop/gantt?period=week", lambda route: route.fulfill(json={
            "start":"2026-12-15T00:00:00Z", "now":"2026-12-20T00:00:00Z", "end":"2026-12-21T00:00:00Z",
            "items":[{"room":"main", "task_id":"T-held", "title":"Выкатить пульт", "status":"in_progress", "bars":[
                {"kind":"work", "label":"работа", "actor":"Acer",
                 "start":"2026-12-16T00:00:00Z", "end":"2026-12-19T00:00:00Z"},
                {"kind":"plan", "label":"план", "actor":"",
                 "start":"2026-12-19T00:00:00Z", "end":"2026-12-21T00:00:00Z"}]}]}))
        await panel.get_by_role("button", name="7 дней").click()
        await expect(panel.get_by_role("button", name="7 дней")).to_have_attribute("aria-pressed", "true")
        await expect(panel.locator(".gantt-bar[data-kind=plan]")).to_have_count(1)
        work = panel.locator(".gantt-bar[data-kind=work]")
        ratio = await work.evaluate("el => el.getBoundingClientRect().width / el.parentNode.clientWidth")
        assert ratio == pytest.approx(0.5, abs=0.01)
        for width in (1280, 768, 375):
            await page.set_viewport_size({"width": width, "height": 820})
            assert await panel.evaluate("""el => [el, ...el.querySelectorAll('.gantt-track,.gantt-rows')].every(
                item => item.scrollWidth <= item.clientWidth + 1)""")
            await browser.shot(page, f"gantt-{width}")
        await panel.get_by_role("button", name="Выкатить пульт", exact=False).click()
        await expect(browser.window(page, "office").locator('[data-card="task:main:T-held"]')).to_be_visible()
        assert not errors
    finally:
        await page.context.close()
