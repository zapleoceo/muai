"""Семейное дерево на синтетическом наборе без доступа к семейному архиву."""
# ruff: noqa: F811
import pytest
from test_console_browser import (  # noqa: F401
    chromium,
    no_sideways_scroll,
    open_console,
    served,
    window,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_family_branch_and_editor(chromium, served, width):
    data = {
        "people": [{"name": f"Персона {i}", "id": str(i), "rev": 1, "birth": f"19{i}0"} for i in range(1, 6)],
        "relations": [{"id": str(i), "from_id": a, "to_id": b, "kind": kind, "rev": 1}
                      for i, (a, b, kind) in enumerate([
                          ("1", "3", "parent"), ("2", "3", "parent"),
                          ("3", "4", "parent"), ("3", "5", "partner"),
                      ])],
        "sources": [],
    }

    async def family(route):
        if route.request.method == "GET":
            return await route.fulfill(json=data)
        rows = data[route.request.url.split("/")[-1]]
        body = route.request.post_data_json
        assert not {"actor", "updated_at"}.intersection(body)
        if "id" in body:
            row = next(r for r in rows if r["id"] == body["id"])
            assert body["rev"] == row["rev"]
        else:
            assert body["rev"] == 0
            row = {"id": "new"}
            rows.append(row)
        row.update(body)
        row["rev"] += 1
        return await route.fulfill(json=row)

    page, problems = await open_console(chromium, served, width)
    try:
        await page.route("**/console/api/family**", family)
        await page.evaluate("location.hash='family-tree'")
        panel = window(page, "vera").locator(".ft-page")
        profile = panel.locator(".ft-profile")
        await profile.get_by_text("Персона 3", exact=True).wait_for()
        assert await panel.locator(".ft-node").count() == 5
        assert await panel.evaluate("el=>el.scrollWidth <= el.clientWidth + 1")
        assert await no_sideways_scroll(page)
        await panel.locator(".ft-node").filter(has_text="Персона 1").click()
        assert await panel.locator(".ft-node").count() == 2
        await panel.get_by_text("Источники", exact=True).click()
        await panel.get_by_text("Добавить источник").click()
        dialog = page.locator("dialog[open]")
        await dialog.get_by_label("Название источника").fill("Архив <img>")
        await dialog.get_by_label("Ссылка").fill("https://example.org/")
        await dialog.get_by_text("Сохранить", exact=True).click()
        await panel.get_by_text("Архив <img>").wait_for()
        assert not await panel.locator("img").count()
        await panel.get_by_text("Добавить человека").click()
        await dialog.get_by_label("Имя", exact=True).fill("Персона 6")
        await dialog.get_by_label("Архив <img>").check()
        await dialog.get_by_text("Сохранить", exact=True).click()
        await profile.get_by_text("Персона 6").wait_for()
        assert await profile.locator("a").get_attribute("href") == "https://example.org/"
        await profile.get_by_text("Добавить связь").click()
        await dialog.get_by_role("combobox", name="Ребёнок", exact=True).select_option("1")
        await dialog.get_by_text("Сохранить", exact=True).click()
        await profile.get_by_text("Ребёнок · Персона 1").wait_for()
        await profile.get_by_label("Изменить человека").click()
        await dialog.get_by_label("Достоверность").fill("Гипотеза")
        await dialog.get_by_text("Сохранить", exact=True).click()
        await profile.get_by_text("Достоверность · Гипотеза").wait_for()
        assert data["people"][-1]["rev"] == 2
        assert data["people"][-1]["source_ids"] == ["new"]
        await panel.get_by_label("Поиск по семье").fill("Персона 5")
        await panel.locator(".ft-list button").click()
        await profile.get_by_text("Персона 5", exact=True).wait_for()
        assert not problems
    finally:
        await page.context.close()
