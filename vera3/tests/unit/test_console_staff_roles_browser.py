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
        body = route.request.post_data_json
        requests.append({k: v for k, v in body.items() if k != "request_id"})
        await route.fulfill(json={"id": body["request_id"], "at": "2026-12-25T10:00:00.000+00:00",
                                  "state": "done", "task": body["task"], "read_only": False,
                                  "role": "translator", "tool": "translate",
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
        await expect(graph.locator(".am-node[data-role]")).to_have_count(10)
        await expect(graph.locator("vera-agent-orbit")).to_have_count(0)
        await expect(graph.locator(".am-roster")).to_be_visible()
        # A plain roster must remain in the page flow at phone and desktop widths:
        # the first/last button must not be clipped by a nested scrolling stage.
        assert await graph.locator(".am-roster").evaluate("""el => {
            const bounds = el.getBoundingClientRect();
            return [...el.querySelectorAll('.am-node')].every(button => {
                const r = button.getBoundingClientRect();
                return r.top >= bounds.top && r.bottom <= bounds.bottom + 1;
            }) && getComputedStyle(el.parentElement).overflowY === 'visible';
        }""")
        await browser.shot(page, f"roles-{width}")
        for name in ("Разработка", "ОТК", "SnifferBot", "Секретарь", "Сыщик-поисковик", "Переводчик"):
            await expect(graph.get_by_role("button", name=name, exact=True)).to_have_count(1)
        await expect(graph.locator(".am-node[data-kind=dispatcher]")).to_have_count(1)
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
        await panel.locator(".am-system").get_by_role("button", name="Диспетчер").click()
        await expect(panel.get_by_label("Промпт агента")).to_be_visible()
        await expect(panel.locator(".ag-access")).to_have_count(2)
        await graph.get_by_label("Выбрать агента").select_option(label="Редактор")
        editor = panel.locator('[data-key="prompt:editor:outgoing-editor"]')
        style = editor.get_by_label("Промпт агента")
        await expect(style).to_be_editable()
        await expect(panel.locator(".role-edit")).to_have_count(1)
        updated = (await style.input_value()).split("\n\n", 1)[0] + "\n\nСначала напиши итог."
        await style.fill(updated)
        await editor.get_by_text("Сохранить", exact=True).click()
        await expect(editor).to_contain_text("Сохранено")
        await expect(style).to_have_value(updated)
        await graph.get_by_label("Выбрать агента").select_option(label="Секретарь")
        await expect(panel.locator(".am-staff")).to_contain_text("Разбирает входящие")
        await expect(panel.locator(".am-system")).to_have_count(0)
        await browser.shot(page, f"secretary-{width}")
        await graph.get_by_label("Выбрать агента").select_option(value="")
        await graph.locator('.am-node[data-role="developer"]').click()
        await expect(panel.locator(".role-edit")).to_be_visible()
        await graph.locator(".am-back").click()
        await graph.locator('[data-role="secretary"]').click()
        await expect(panel.locator(".role-tool")).not_to_have_count(0)
        await panel.locator('[data-key="tool:dispatcher"] > summary').click()
        await expect(panel.locator(".ag-dispatch")).to_be_visible()
        await panel.locator('[data-key="tool:dispatcher"] > summary').click()
        field = panel.get_by_label("Промпт агента")
        await expect(panel.locator(".role-edit textarea")).to_have_count(1)
        picker = panel.get_by_label("Инструмент", exact=True)
        original = await field.input_value()
        assert "\n\n" in original
        edited = "Выбери подходящий инструмент для задачи\n\n" + original.split("\n\n", 1)[1]
        await field.fill("Только эта инструкция")
        await panel.locator(".role-edit").get_by_text("Сохранить", exact=True).click()
        await panel.get_by_role("button", name="Вернуть общее начало").click()
        assert (await field.input_value()).endswith("\n\nТолько эта инструкция")
        await field.fill(edited)
        await graph.get_by_label("Выбрать агента").select_option(label="Переводчик")
        await graph.get_by_label("Выбрать агента").select_option(label="Секретарь")
        await expect(field).to_have_value(edited)
        await panel.locator(".role-edit").get_by_text("Сохранить", exact=True).click()
        dialog = page.locator(".inspector[open]")
        await expect(dialog).to_contain_text("Изменить общую инструкцию?")
        await dialog.get_by_role("button", name="Применить ко всем").click()
        await expect(panel.locator(".role-edit")).to_contain_text("Сохранено")
        await picker.select_option("triage")
        assert (await field.input_value()).startswith("Выбери подходящий инструмент для задачи\n\n")
        await picker.select_option("dispatcher")
        await expect(field).to_have_value(edited)
        await browser.shot(page, f"role-secretary-{width}")
        await graph.get_by_label("Выбрать агента").select_option(label="Переводчик")
        await expect(field).to_be_visible()
        await expect(picker).to_have_count(0)
        await field.fill("Переводи на язык получателя.")
        await panel.locator(".role-edit").get_by_text("Сохранить", exact=True).click()
        await expect(panel.locator(".role-edit")).to_contain_text("Сохранено")
        await expect(field).to_have_value("Переводи на язык получателя.")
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
        await graph.get_by_label("Выбрать агента").select_option(label="Вера")
        await panel.get_by_role("button", name="Источники Веры").click()
        await page.wait_for_url("**/#sources")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
