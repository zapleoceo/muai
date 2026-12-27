"""Canonical board stages drive the Office summary, lists, locations and route tones."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
import test_virtual_office_browser as office_fixture
from playwright.async_api import expect

served = office_fixture.served
chromium = office_fixture.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_stale_raw_status_cannot_override_current_board_stage(served, chromium, width):
    stages = [
        ("new", "stale_progress"), ("work", "stale_progress"), ("check", "stale_progress"),
        ("release", "lease_expired"), ("waiting", "stale_progress"), ("me", "stale_progress"),
        ("paused", "stale_progress"), ("stuck", "lease_expired"), (None, "stale_progress"),
        (None, "waiting"), ("done", "done"),
    ]
    now = datetime.now(UTC).isoformat()
    cards = []
    for n, (stage, state) in enumerate(stages):
        public = {"room": "main", "task_id": f"stage-{n}", "title": f"Карточка стадии {n}"}
        card = {**public, "public_route": public, "area": "work", "created_at": now, "priority": 2,
                "state": state, "holder": None, "asks_owner": False}
        if stage is not None:
            card["board_stage"] = stage
        if stage in ("check", "waiting"):
            card["review"] = "passed"  # old accepted proof must not override the current stage
        if stage == "work":
            card["holder"] = {"agent": "office_executor", "session": "synthetic"}
        cards.append(card)

    async def board(route):
        await route.fulfill(json={"generated_at": now, "items": cards, "cursor": 0,
                                  "done_day": {"all": 1}, "done_projects": {}})

    fixtures = {"inbox_error": False, "scope_board": True, "routes": {"**/console/api/queue/board": board}}
    page, errors = await office_fixture._open(chromium, served, width, fixtures)
    try:
        office = page.locator("#launcher .vo-office")
        for key, count in (("total", "10"), ("wait", "3"), ("problems", "2")):
            await expect(office.locator(f"[data-vo-metric={key}] strong")).to_have_text(count)
        await expect(office_fixture._station(office, "watch").locator("strong")).to_have_text("2")
        await expect(office_fixture._station(office, "check").locator("strong")).to_have_text("1")
        await expect(office_fixture._station(office, "release").locator("strong")).to_have_text("1")
        await office.locator("[data-vo-metric=problems]").click()
        panel = office.locator("[data-vo-department-detail=problems]")
        await expect(panel.locator(".vo-card")).to_have_count(2)
        await expect(panel.locator(".vo-card")).to_contain_text(["Карточка стадии 7", "Карточка стадии 8"])
        await expect(panel).to_contain_text("исполнитель пропал")
        await expect(panel).to_contain_text("нет движения")
        await office_fixture._station(office, "watch").click()
        await expect(office.locator("[data-vo-department-detail=watch] .vo-card")).to_have_count(2)
        result = await page.evaluate("""async cards => {
          const m = await import('./static/js/shell/virtual-office-model.js');
          const f = await import('./static/js/shell/virtual-office-flow.js');
          const r = await import('./static/js/shell/office-route-data.js');
          const board = {items:cards};
          const view = cards.map(c => [m.cardView(c).stage, m.cardView(c).word, m.placeOf(c), r.routeState(c)]);
          return {view, wait:f.flowCards(board, 'wait').map(c=>c.id),
            problems:f.flowCards(board,'problems').map(c=>c.id),
            watch:m.cardsAt(board,'watch').map(c=>c.id),
            load:m.cardLoad(m.openCards(board).map(m.cardView)),
            release:m.cardsAt(board,'release').map(c=>c.id)};
        }""", cards)
        assert result["wait"] == ["stage-4", "stage-5", "stage-9"]
        assert result["problems"] == result["watch"] == ["stage-7", "stage-8"]
        assert result["release"] == ["stage-3"]
        assert result["view"][2] == ["waiting", "На проверке", "check", "wait"]
        assert result["view"][3] == ["waiting", "На выпуске", "release", "wait"]
        assert result["view"][4] == ["waiting", "Ждёт", "queue", "wait"]
        assert result["view"][6] == ["waiting", "На паузе", "queue", "wait"]
        assert result["view"][1][0:2] == ["work", "В работе"] and result["view"][1][3] == "work"
        assert result["load"] == {"work": 1, "waiting": 6, "asks": 1, "stuck": 2}
        assert not errors
    finally:
        await page.context.close()
