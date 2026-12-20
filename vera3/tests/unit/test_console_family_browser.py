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
from vera_shared import family


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_family_branch_and_editor(chromium, served, width):
    people = {}
    for i in range(1, 6):
        person = await family.save("people", {"name": f"Персона {i}", "birth": f"19{i}0"}, actor="fixture")
        people[i] = person["id"]
    for a, b, kind in [(1, 3, "parent"), (2, 3, "parent"), (3, 4, "parent"), (3, 5, "partner")]:
        await family.save("relations", {"from_id": people[a], "to_id": people[b], "kind": kind}, actor="fixture")

    page, problems = await open_console(chromium, served, width)
    try:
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
        await dialog.get_by_role("combobox", name="Ребёнок", exact=True).select_option(people[1])
        await dialog.get_by_text("Сохранить", exact=True).click()
        await profile.get_by_text("Ребёнок · Персона 1").wait_for()
        await profile.get_by_label("Изменить человека").click()
        await dialog.get_by_label("Достоверность").fill("Гипотеза")
        await dialog.get_by_text("Сохранить", exact=True).click()
        await profile.get_by_text("Достоверность · Гипотеза").wait_for()
        data = await family.read_tree()
        added = next(row for row in data["people"] if row["name"] == "Персона 6")
        assert added["rev"] == 2
        assert added["actor"] == "owner"
        assert added["source_ids"] == [data["sources"][0]["id"]]
        await panel.get_by_label("Поиск по семье").fill("Персона 5")
        await panel.locator(".ft-list button").click()
        await profile.get_by_text("Персона 5", exact=True).wait_for()
        assert not problems
    finally:
        await page.context.close()
