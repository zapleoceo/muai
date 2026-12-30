"""Адаптивные экраны Веры на локальных данных."""
# ruff: noqa: F811
import os
from pathlib import Path

import pytest
from dashboard.auth import OWNER_ID
from test_console_browser import (  # noqa: F401
    WIDTHS,
    chromium,
    no_sideways_scroll,
    open_console,
    served,
    window,
)
from vera_shared import family
from vera_shared.graph import repo
from wiki_kit import knowledge_tables


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375, 768, 1280])
async def test_vera_layout(served, chromium, width, monkeypatch):
    await knowledge_tables()
    monkeypatch.setitem(WIDTHS, 320, 680)
    people = []
    names = ["Ирина", "Михаил", "Анна", "Виктор", "София"]
    for index, name in enumerate(names):
        person = await family.save("people", {"name": name, "birth": str(1950 + 12 * index)}, actor="fixture")
        people.append(person["id"])
    for a, b, kind in [(0, 2, "parent"), (1, 2, "parent"), (2, 3, "partner"), (2, 4, "parent")]:
        await family.save("relations", {"from_id": people[a], "to_id": people[b], "kind": kind}, actor="fixture")
    entities = [await repo.upsert_entity(type="person", name=n, source="telegram", identifier=f"user:{i or OWNER_ID}")
                for i, n in enumerate(names)]
    for person in entities[1:]:
        await repo.upsert_relationship(subject_entity_id=entities[0], object_entity_id=person,
                                       predicate="coworker_of", confidence=0.8)
    for a, b in ((1, 2), (3, 4)):
        await repo.upsert_relationship(subject_entity_id=entities[a], object_entity_id=entities[b],
                                       predicate="coworker_of", confidence=0.8)
    page, errors = await open_console(chromium, served, width, "#family-tree")

    async def hub_status(route):
        await route.fulfill(json={"total": 2, "connected": 1, "categories": [
            {"id": "office", "title": "Офис", "connectors": [
            {"id": "office/calendar", "title": "Календарь", "enabled": True, "state": "pending"},
            {"id": "office/documents", "title": "Документы", "enabled": False, "state": "off"},
        ]}]})

    await page.route("**/console/api/hub/status", hub_status)
    await page.reload()
    try:
        for section in ("family-tree", "vera-people", "sources", "processing", "connectors", "agent-access",
                        "hub", "connected", "hublog", "vera-hub-edit", "office-journal", "vera-search"):
            await page.evaluate("key => location.hash = key", section)
            vera = {"family-tree", "vera-people", "sources", "processing", "vera-search"}
            panel = window(page, "vera" if section in vera else "office")
            # Журнал вызовов открывается карточкой: на узком экране она закрывает список.
            view = panel.locator(".inspector h2" if section == "hublog" else ".content h1:visible").first
            await view.wait_for()
            if section == "hub":
                await panel.get_by_role("heading", name="Инструменты агентов", exact=True).wait_for()
            if section == "family-tree":
                await panel.locator(".ft-graph-node").first.wait_for()
            if section == "vera-people":
                await panel.locator(".vera-map-viewport[data-people='4']").wait_for()
            if section == "sources":
                title = panel.locator(".vera-history .copy b")
                await title.wait_for()
                assert await title.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
            if section == "connectors":
                await panel.locator(".cn-row").first.wait_for()
            if folder := os.environ.get("VERA_SHOTS"):
                await page.screenshot(path=Path(folder) / f"{section}-{width}.png")
            scroll = await panel.locator(".content").evaluate("e => e.scrollWidth - e.clientWidth")
            assert scroll <= 2, section
            assert await no_sideways_scroll(page), section
        assert not errors
    finally:
        await page.context.close()
