"""Owner-facing roles use the real directory and isolated receipts. No model calls."""
import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
async def test_role_map_and_assignment(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    requests = []

    async def answer(route):
        requests.append(route.request.post_data_json)
        await route.fulfill(json={"role": "translator", "tool": "translate",
                                  "reason": "Выбран перевод текста", "result": "Good morning"})

    async def activity(route):
        data = {"items": [{"id": "room:1", "at": "2026-12-20T15:58:00", "label": "Передача поручения",
                           "source": {"agent": "vera"}, "target": {"agent": "dispatcher"}}], "broker": [
            {"at": "2026-12-20T16:00:00", "id": "r1", "agent": "translate", "role": "translator",
             "reason": "Пользователь попросил перевод", "success": True},
            {"at": "2026-12-20T15:55:00", "id": "r2", "agent": "dispatcher", "role": "secretary",
             "reason": None, "success": True},
        ]}
        await route.fulfill(json=data)

    try:
        await page.route("**/agents/activity", activity)
        await page.route("**/agents/assign", answer)
        await page.evaluate("location.hash='agents-live'")
        graph = page.locator(".am-shell")
        panel = graph.locator(".am-panel")
        await expect(graph.locator(".am-node[data-role]")).to_have_count(9)
        await browser.shot(page, f"roles-{width}")
        for name in ("Разработка", "ОТК", "SnifferBot", "Секретарь", "Сыщик-поисковик", "Переводчик"):
            await expect(graph.get_by_role("button", name=name, exact=True)).to_have_count(1)
        await expect(graph.locator(".am-node[data-kind=dispatcher]")).to_have_count(0)
        await expect(graph.locator(".am-history")).to_contain_text("Пользователь попросил перевод")
        await expect(graph.locator(".am-history")).to_contain_text("Причина выбора не записана")
        await expect(graph.locator(".am-history")).to_contain_text("Передача поручения")
        await graph.locator('.am-node[data-kind="coordinator"]').click()
        await expect(panel.locator(".am-system")).to_contain_text("Центр управления Офисом")
        await expect(panel.locator(".am-signals")).to_contain_text("Диспетчер")
        await expect(panel.locator(".ag-settings")).to_have_count(0)
        await expect(panel.get_by_role("navigation", name="Разделы Веры").get_by_role("button")).to_have_count(3)
        assert await graph.evaluate("""el => {
            const map = el.querySelector('.am-graphic').getBoundingClientRect();
            const panel = el.querySelector('.am-panel').getBoundingClientRect();
            const heading = el.querySelector('.am-identity').getBoundingClientRect();
            return (map.bottom <= panel.top + 1 || map.right <= panel.left + 1)
                && heading.top > 0 && heading.bottom < innerHeight;
        }""")
        await browser.shot(page, f"vera-{width}")
        await panel.locator(".am-system").get_by_role("button", name="Секретарь").click()
        await expect(panel.locator(".am-staff")).to_contain_text("Разбирает входящие")
        await expect(panel.locator(".am-system")).to_have_count(0)
        await browser.shot(page, f"secretary-{width}")
        await graph.get_by_label("Участник карты").select_option(value="")
        await graph.locator('.am-node[data-role="developer"]').click()
        await expect(panel.locator(".role-edit")).to_be_visible()
        await graph.locator(".am-back").click()
        await graph.locator('[data-role="secretary"]').click()
        await expect(panel.locator(".role-tool")).not_to_have_count(0)
        await panel.locator('[data-key="tool:dispatcher"] > summary').click()
        await expect(panel.locator(".ag-dispatch")).to_be_visible()
        await panel.locator('[data-key="tool:dispatcher"] > summary').click()
        field = panel.get_by_label("Цель и общий промпт")
        await field.fill("Выбери подходящий инструмент для задачи")
        await graph.get_by_label("Участник карты").select_option(label="Переводчик")
        await graph.get_by_label("Участник карты").select_option(label="Секретарь")
        await expect(field).to_have_value("Выбери подходящий инструмент для задачи")
        await panel.locator(".role-edit").get_by_text("Сохранить", exact=True).click()
        await expect(panel.locator(".role-edit")).to_contain_text("Сохранено")
        await browser.shot(page, f"role-secretary-{width}")
        await graph.get_by_label("Участник карты").select_option(label="Переводчик")
        await panel.locator(".role-tool > summary").click()
        await expect(panel.get_by_label("Промпт инструмента")).to_be_visible()
        assert await panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
        await page.get_by_role("button", name="Поручить задачу", exact=True).click()
        dialog = page.locator(".inspector[open]")
        await expect(dialog.get_by_label("Сотрудник")).to_have_value("translator")
        await dialog.get_by_label("Задача", exact=True).fill("Переведи доброе утро")
        await dialog.get_by_role("button", name="Поручить", exact=True).click()
        await expect(dialog).to_contain_text("Good morning")
        await expect(dialog).to_contain_text("Выбран перевод текста")
        await browser.shot(page, f"role-assignment-{width}")
        assert requests == [{"role": "translator", "task": "Переведи доброе утро"}]
        await dialog.get_by_role("button", name="Закрыть карточку").click()
        await graph.get_by_label("Участник карты").select_option(label="Вера")
        await panel.get_by_role("button", name="Источники Веры").click()
        await page.wait_for_url("**/#sources")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
