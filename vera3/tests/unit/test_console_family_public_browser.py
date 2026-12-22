"""Real anonymous browser entry point without owner cookies or live data."""
# ruff: noqa: F811
import pytest
from test_console_browser import chromium, served  # noqa: F401
from test_console_family_public import PUBLIC, flag, synthetic_photo  # noqa: F401
from vera_shared import family


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_public_family_live_tree_is_read_only(chromium, served, flag, width):
    flag["family_public_read"] = "1"
    saved = await family.save("people", {
        "name": "Тестовый корень", "birth": "1900",
        "notes": ("Тестовая биография\nФото профиля: data:image/jpeg;base64," + synthetic_photo() +
                  "\nФото профиля: data:image/jpeg;base64," + synthetic_photo("coral")),
    }, actor="fixture")
    child = await family.save("people", {"name": "Тестовый потомок"}, actor="fixture")
    await family.save("relations", {"from_id": saved["id"], "to_id": child["id"], "kind": "parent"}, actor="fixture")
    page = await chromium.new_page(viewport={"width": width, "height": 850})
    requests = []
    page.on("request", lambda request: requests.append((request.method, request.url)))
    try:
        response = await page.goto(served + PUBLIC)
        assert response.status == 200
        graph = page.get_by_role("region", name="Схема семейного дерева")
        await graph.get_by_role("button", name="Тестовый корень", exact=True).click()
        profile = page.get_by_role("complementary", name="Карточка человека")
        await profile.get_by_text("Тестовая биография", exact=True).wait_for()
        await profile.get_by_role("img", name="Портрет: Тестовый корень").wait_for()
        await profile.get_by_role("img", name="Фотография 2: Тестовый корень").wait_for()
        await page.wait_for_function(
            "document.querySelector('.ft-photo-grid img:nth-child(2)').naturalWidth > 0"
        )
        assert not await page.get_by_role("button", name="Изменить", exact=True).count()
        assert not await page.locator("form, dialog, .ft-edit").count()
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
        await family.save("people", {"id": child["id"], "rev": child["rev"], "name": "Новая запись"},
                          actor="fixture")
        await page.get_by_role("button", name="Обновить дерево", exact=True).click()
        await graph.get_by_role("button", name="Новая запись", exact=True).wait_for()
        flag["family_public_read"] = "0"
        await page.get_by_role("button", name="Обновить дерево", exact=True).click()
        await page.get_by_text("Дерево недоступно.", exact=True).wait_for()
        assert not await graph.count()
        assert all(method == "GET" and "/console/api/" not in url for method, url in requests)
    finally:
        await page.context.close()
