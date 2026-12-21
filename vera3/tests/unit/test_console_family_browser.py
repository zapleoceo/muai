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
async def test_family_full_graph_and_editor(chromium, served, width):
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
        graph = panel.get_by_role("region", name="Схема семейного дерева")
        nodes = graph.locator(".ft-graph-node")
        assert await nodes.count() == 5
        assert await graph.locator(".ft-edge").count() == 4
        assert await panel.evaluate("el=>el.scrollWidth <= el.clientWidth + 1")
        assert await no_sideways_scroll(page)
        initial_scale = await panel.locator(".ft-graph-scale").inner_text()
        await panel.get_by_label("Приблизить").click()
        assert initial_scale != await panel.locator(".ft-graph-scale").inner_text()
        await panel.get_by_label("Показать всё").click()
        overview = await panel.locator(".ft-graph-scale").inner_text()
        assert int(overview.rstrip("%")) <= int(initial_scale.rstrip("%"))
        first = graph.get_by_role("button", name="Персона 1", exact=True)
        await first.click()
        await profile.get_by_text("Персона 1", exact=True).wait_for()
        assert await first.get_attribute("aria-pressed") == "true"
        assert await nodes.count() == 5
        if width == 1280:
            assert (await profile.bounding_box())["x"] > (await graph.bounding_box())["x"]
        await panel.get_by_role("button", name="Источники", exact=True).click()
        dialog = page.locator("dialog[open]")
        await dialog.get_by_role("button", name="Добавить источник").click()
        await dialog.get_by_label("Название источника").fill("Архив <img>")
        await dialog.get_by_label("Ссылка").fill("https://example.org/")
        await dialog.get_by_role("button", name="Сохранить в Вере").click()
        await panel.get_by_text("Сохранено в Вере").wait_for()
        await panel.get_by_role("button", name="Источники", exact=True).click()
        await dialog.get_by_text("Архив <img>").wait_for()
        assert not await dialog.locator("img").count()
        await dialog.get_by_label("Закрыть карточку").click()
        await panel.get_by_text("Добавить человека").click()
        await dialog.get_by_label("Имя", exact=True).fill("Персона 6")
        await dialog.get_by_label("Архив <img>").check()
        await dialog.get_by_role("button", name="Сохранить в Вере").click()
        await profile.get_by_text("Персона 6").wait_for()
        assert await profile.locator("a").get_attribute("href") == "https://example.org/"
        await profile.get_by_text("Добавить связь").click()
        await dialog.get_by_role("combobox", name="Ребёнок", exact=True).select_option(people[1])
        await dialog.get_by_role("button", name="Сохранить в Вере").click()
        await profile.get_by_text("Ребёнок · Персона 1").wait_for()
        await profile.get_by_role("button", name="Изменить", exact=True).click()
        await dialog.get_by_label("Достоверность").fill("Гипотеза")
        await dialog.get_by_role("button", name="Сохранить в Вере").click()
        await profile.get_by_text("Достоверность · Гипотеза").wait_for()
        data = await family.read_tree()
        added = next(row for row in data["people"] if row["name"] == "Персона 6")
        assert added["rev"] == 2
        assert added["actor"] == "owner"
        assert added["source_ids"] == [data["sources"][0]["id"]]
        await panel.get_by_label("Поиск по семье").fill("Персона 5")
        await panel.locator(".ft-results button").click()
        await profile.get_by_text("Персона 5", exact=True).wait_for()
        assert await nodes.count() == 6
        assert not problems
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_large_family_branch_and_overview(chromium, served, width):
    people = [await family.save("people", {"name": f"Участник {i}"}, actor="fixture") for i in range(14)]
    for a, b in [(0, 1), (1, 3), (2, 3), *((3, i) for i in range(4, 14))]:
        data = {"from_id": people[a]["id"], "to_id": people[b]["id"], "kind": "parent"}
        await family.save("relations", data, actor="fixture")
    page, problems = await open_console(chromium, served, width)
    try:
        await page.evaluate("location.hash='family-tree'")
        panel = window(page, "vera").locator(".ft-page")
        branch = panel.get_by_role("region", name="Ближайшие родственники")
        await branch.locator(".ft-anchor").wait_for(timeout=5000)
        assert await branch.locator(".ft-relative").count() == 12
        assert await branch.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert await branch.locator(".ft-children button").evaluate_all(
            "cards => new Set(cards.map(card => card.offsetTop)).size > 1"
        )
        await branch.get_by_role("button", name="Участник 1", exact=True).click()
        assert await branch.locator(".ft-anchor").text_content() == "Участник 1"
        await panel.get_by_role("button", name="Всё дерево", exact=True).click()
        graph = panel.get_by_role("region", name="Схема семейного дерева")
        await graph.wait_for()
        assert await graph.locator(".ft-graph-node").count() == 14
        assert await graph.locator(".ft-edge").count() == 13
        positions = await graph.locator(".ft-graph-node").evaluate_all(
            "nodes => Object.fromEntries(nodes.map(n => [n.title, n.offsetTop]))"
        )
        assert positions["Участник 1"] == positions["Участник 2"] < positions["Участник 3"]
        await panel.get_by_role("button", name="Ближайшие", exact=True).click()
        assert await branch.locator(".ft-anchor").text_content() == "Участник 1"
        assert not problems
    finally:
        await page.context.close()
