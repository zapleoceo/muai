"""Семейное дерево на синтетическом наборе без доступа к семейному архиву."""
# ruff: noqa: F811
import pytest
from dashboard.auth import OWNER_ID
from test_console_browser import (  # noqa: F401
    answers,
    chromium,
    no_sideways_scroll,
    open_console,
    served,
    window,
)
from vera_shared import family
from vera_shared.graph import repo
from vera_shared.knowledge.entity_keys import entity_key
from wiki_kit import add_event, add_fact, knowledge_tables


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_explicit_wiki_navigation_returns_from_family_to_topics(chromium, served, width):
    await knowledge_tables()
    page, problems = await open_console(chromium, served, width, "#vera-wiki")
    try:
        vera = window(page, "vera")
        wiki = vera.locator('[data-view="vera-wiki"]')
        search = wiki.get_by_role("searchbox", name="Поиск по Wiki")
        family_heading = wiki.get_by_role("heading", name="Генеалогическое дерево", exact=True)
        await search.fill("сохранённый поиск")
        await wiki.get_by_role("button", name="Про меня", exact=True).click()
        await family_heading.wait_for()
        await page.wait_for_url("**/#family-tree")
        async with answers(page, ["vera/wiki/owner"]):
            await vera.get_by_role("button", name="Обновить раздел").click()
        await family_heading.wait_for()

        if width == 375:
            picker = vera.get_by_label("Все разделы", exact=True)
            assert await picker.input_value() == "vera-wiki"
            await picker.click()
            options = page.locator(".ctl-options")
            choose = options.locator('[role="option"][aria-selected="true"]')
            assert await choose.count() == 1, (await picker.get_attribute("aria-expanded"),
                                               await options.all_text_contents(), problems)
            assert (await choose.inner_text()).startswith("Wiki")
            await choose.click()
        else:
            await vera.locator('aside [data-section="vera-wiki"]').click()
        await page.wait_for_url("**/#vera-wiki")
        await search.wait_for()
        assert await search.input_value() == "сохранённый поиск"
        assert not await family_heading.count()

        await page.evaluate("location.hash = 'family-tree'")
        await family_heading.wait_for()
        await page.evaluate("location.hash = 'vera-wiki'")
        await search.wait_for()
        assert await search.input_value() == "сохранённый поиск"
        assert not await family_heading.count()
        assert not problems
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_family_full_graph_and_editor(chromium, served, width):
    await knowledge_tables()
    owner = await repo.upsert_entity(type="person", name="Синтетический владелец",
                                     source="telegram", identifier=f"user:{OWNER_ID}")
    await add_fact(entity_key(owner), await add_event("owner-fact"), "Выдуманный факт владельца",
                   key="owner-fact", status="confirmed")
    people = {}
    for i in range(1, 6):
        person = await family.save("people", {"name": f"Персона {i}", "birth": f"19{i}0"}, actor="fixture")
        people[i] = person["id"]
    for a, b, kind in [(1, 3, "parent"), (2, 3, "parent"), (3, 4, "parent"), (3, 5, "partner")]:
        await family.save("relations", {"from_id": people[a], "to_id": people[b], "kind": kind}, actor="fixture")
    before = await family.read_tree()

    page, problems = await open_console(chromium, served, width, "#family-tree")
    try:
        window_ = window(page, "vera")
        wiki = window_.locator('[data-view="vera-wiki"]')
        await wiki.get_by_role("heading", name="Про меня", exact=True).wait_for()
        await wiki.get_by_text("Выдуманный факт владельца", exact=True).wait_for()
        await wiki.get_by_role("heading", name="Генеалогическое дерево", exact=True).wait_for()
        assert not await window_.locator('aside [data-section="family-tree"]').count()
        panel = wiki.locator(".ft-page")
        profile = panel.locator(".ft-profile")
        await profile.get_by_text("Персона 3", exact=True).wait_for()
        assert await family.read_tree() == before
        await wiki.get_by_role("button", name="Все темы", exact=True).click()
        await page.wait_for_url("**/#vera-wiki")
        await wiki.get_by_role("button", name="Про меня", exact=True).click()
        await page.wait_for_url("**/#family-tree")
        await profile.get_by_text("Персона 3", exact=True).wait_for()
        assert await family.read_tree() == before
        graph = panel.get_by_role("region", name="Схема семейного дерева")
        nodes = graph.locator(".ft-graph-node")
        assert await nodes.count() == 5
        assert await graph.locator(".ft-edge").count() == 4
        assert await panel.evaluate("el=>el.scrollWidth <= el.clientWidth + 1")
        assert await no_sideways_scroll(page)
        scale = panel.locator(".ft-graph-scale")
        await scale.filter(has_text="%").wait_for()  # the first layout fills it after the nodes appear
        initial_scale = await scale.inner_text()
        await panel.get_by_label("Приблизить").click()
        assert initial_scale != await scale.inner_text()
        await panel.get_by_label("Показать всё").click()
        overview = await scale.inner_text()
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
        await panel.get_by_role("region", name="Схема семейного дерева").wait_for()
        await panel.get_by_role("button", name="Ближайшие", exact=True).click()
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
        await panel.get_by_role("button", name="Все типы связей").click()
        assert await panel.get_by_role("button", name="Все типы связей").get_attribute("aria-pressed") == "true"
        await panel.get_by_role("button", name="Ближайшие", exact=True).click()
        assert await branch.locator(".ft-anchor").text_content() == "Участник 1"
        assert not problems
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_family_union_branches_and_gender_legend(chromium, served, width):
    people = {}
    for n, gender in enumerate(("male", "female", "female", "male", "female", "unknown", "unknown", "unknown")):
        person = await family.save("people", {"name": f"Узел {n}", "gender": gender}, actor="fixture")
        people[n] = person["id"]
    edges = [
        (0, 1, "spouse"), (0, 2, "partner"), (0, 3, "parent"), (1, 3, "parent"),
        (0, 4, "parent"), (2, 4, "parent"), (0, 5, "parent"), (5, 6, "sibling"), (2, 7, "parent"),
    ]
    for a, b, kind in edges:
        await family.save("relations", {"from_id": people[a], "to_id": people[b], "kind": kind}, actor="fixture")
    page, problems = await open_console(chromium, served, width)
    try:
        await page.evaluate("location.hash='family-tree'")
        panel = window(page, "vera").locator(".ft-page")
        graph = panel.get_by_role("region", name="Схема семейного дерева")
        await graph.get_by_role("button", name="Узел 0", exact=True).wait_for()
        assert await graph.locator(".ft-union-dot").count() == 2
        assert await graph.locator(".ft-edge-parent").count() == 4
        assert await graph.locator(".ft-edge-sibling").count() == 1
        assert await graph.locator(".ft-graph-node.ft-gender-male").count() == 2
        assert await graph.locator(".ft-graph-node.ft-gender-female").count() == 3
        assert await graph.locator(".ft-graph-node.ft-gender-unknown").count() == 3
        await panel.locator(".ft-graph-legend").get_by_text("Узел пары", exact=True).wait_for()
        geometry = await graph.evaluate("""el => {
          const wires = [...el.querySelectorAll('.ft-edge-parent')];
          const hubs = [...el.querySelectorAll('.ft-union-dot')].map(n => [n.cx.baseVal.value,n.cy.baseVal.value]);
          const node = name => [...el.querySelectorAll('button')].find(n => n.title === name);
          const from = w => w.points.getItem(0);
          const to = w => w.points.getItem(w.points.numberOfItems - 1);
          const matchingHub = w => hubs.findIndex(([x,y]) => from(w).x === x && from(w).y === y);
          const child = name => wires.find(w => to(w).x === node(name).offsetLeft + node(name).offsetWidth / 2 &&
            to(w).y === node(name).offsetTop);
          const parentPorts = name => {
            const card = node(name);
            const outgoing = p => p.y === card.offsetTop + card.offsetHeight &&
              p.x > card.offsetLeft && p.x < card.offsetLeft + card.offsetWidth;
            return [...el.querySelectorAll('.ft-edge-spouse,.ft-edge-partner')]
              .flatMap(w => [from(w), to(w)]).filter(outgoing).map(p => p.x);
          };
          const usesOwnPort = (parent, kid) => {
            const ports = parentPorts(parent);
            return ports.length > 0 && !ports.includes(from(child(kid)).x);
          };
          return [matchingHub(child('Узел 3')), matchingHub(child('Узел 4')), matchingHub(child('Узел 5')),
                  node('Узел 5').offsetTop === node('Узел 6').offsetTop,
                  matchingHub(child('Узел 7')),
                  child('Узел 5').points.getItem(1).y !== child('Узел 7').points.getItem(1).y,
                  usesOwnPort('Узел 0', 'Узел 5'), usesOwnPort('Узел 2', 'Узел 7')];
        }""")
        assert set(geometry[:2]) == {0, 1}
        assert geometry[2:] == [-1, True, -1, True, True, True]
        assert await no_sideways_scroll(page)
        assert not problems
    finally:
        await page.context.close()

@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_retracted_family_rows_are_hidden_without_changing_registry(chromium, served, width):
    marker = "Отозвано владельцем 01.01.2026"
    source = await family.save("sources", {"title": "Синтетический источник"}, actor="fixture")
    people = [
        await family.save("people", {"name": f"Тестовый узел {i}"}, actor="fixture")
        for i in range(1, 5)
    ]
    a, b, c, d = (row["id"] for row in people)
    for left, right, confidence in [(a, b, "Подтверждено"), (a, c, marker), (a, d, "")]:
        await family.save(
            "relations",
            {"from_id": left, "to_id": right, "kind": "parent", "confidence": confidence},
            actor="fixture",
        )

    page, problems = await open_console(chromium, served, width)
    try:
        await page.evaluate("location.hash='family-tree'")
        panel = window(page, "vera").locator(".ft-page")
        graph = panel.get_by_role("region", name="Схема семейного дерева")
        selected = graph.get_by_role("button", name="Тестовый узел 4", exact=True)
        await selected.click()
        profile = panel.locator(".ft-profile")
        await profile.get_by_role("heading", name="Тестовый узел 4").wait_for()
        await panel.get_by_role("button", name="Ближайшие", exact=True).click()
        branch = panel.locator(".ft-branch")
        await branch.get_by_text("Тестовый узел 4", exact=True).wait_for()
        await panel.get_by_role("button", name="Всё дерево", exact=True).click()
        await profile.get_by_role("button", name="Изменить", exact=True).click()
        editor = page.get_by_role("dialog", name="Человек", exact=True)
        assert await editor.get_by_label("Имя", exact=True).input_value() == "Тестовый узел 4"

        revoked = {k: v for k, v in people[3].items() if k not in {"actor", "updated_at"}}
        revoked.update(confidence=marker, source_ids=[source["id"]])
        await family.save("people", revoked, actor="fixture")
        await panel.get_by_label("Обновить дерево").evaluate("button => button.click()")
        await panel.get_by_text("Людей 3 · Связей 1 · Источников 1", exact=True).wait_for()
        assert not await selected.count()
        assert not await branch.get_by_text("Тестовый узел 4", exact=True).count()
        assert not await editor.count()
        assert not await profile.get_by_role("heading", name="Тестовый узел 4").count()
        assert await graph.locator(".ft-graph-node").count() == 3
        assert await graph.locator(".ft-edge").count() == 1
        await graph.get_by_role("button", name="Тестовый узел 1", exact=True).click()
        await profile.get_by_text("Ребёнок · Тестовый узел 2", exact=True).wait_for()
        assert not await profile.get_by_text("Ребёнок · Тестовый узел 3", exact=True).count()
        await panel.get_by_label("Поиск по семье").fill("Тестовый узел 4")
        await panel.get_by_text("Совпадений нет").wait_for()

        registry = await family.read_tree()
        assert len(registry["people"]) == 4
        assert len(registry["relations"]) == 3
        assert [row["id"] for row in registry["sources"]] == [source["id"]]
        assert not problems
    finally:
        await page.context.close()
