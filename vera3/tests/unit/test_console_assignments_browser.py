"""Progress of an assignment in the console: retries, reopening, reload, failures. The server side is faked."""
import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio


class Server:
    """Rows by key, like the real store. `lose` drops the answer after the row is saved."""

    def __init__(self):
        self.rows, self.keys, self.reads, self.lose, self.pushed = {}, [], 0, False, None

    async def post(self, route):
        body = route.request.post_data_json
        self.keys.append(body["request_id"])
        row = self.rows.setdefault(body["request_id"], {
            "id": body["request_id"], "at": f"2026-12-25T10:0{len(self.rows)}:00.000+00:00", "state": "running",
            "task": body["task"], "read_only": False, "role": body["role"], "by": None})
        if self.lose:
            self.lose = False
            await route.fulfill(status=524, body="timeout")
        else:
            await route.fulfill(json=row)

    async def get(self, route):
        self.reads += 1
        if (key := route.request.url.rsplit("/", 1)[-1]) in self.rows:
            await route.fulfill(json=self.rows[key])
            return
        await route.fulfill(json={"items": sorted(
            (r for r in self.rows.values() if r["id"] != self.pushed), key=lambda r: r["at"], reverse=True)})


async def _open(page):
    await expect(page.locator(".ag-found[data-role]")).to_have_count(10)
    await page.get_by_role("button", name="Поручить задачу", exact=True).click()
    return page.locator(".inspector[open]")


async def test_named_links_are_nodes_and_the_rest_is_text(served, chromium):
    page, errors = await browser.open_console(chromium, served, 375)
    server = Server()
    target = "https://example.org/reports?q=1&lang=ru"
    server.rows["draft"] = {
        "id": "draft", "at": "2026-12-25T10:00:00.000+00:00", "state": "done",
        "task": "Подготовь ответ", "role": "secretary", "tool": "draft",
        "result": f"См. [отчёт]({target})", "result_parts": [
            ["См. ", None], ["отчёт", target], [" <img src=x>", None], ["неактивно", "javascript:void(0)"]]}
    try:
        await page.route(re.compile(r"/agents/assignments"), server.get)
        await page.evaluate("location.hash='agents-live'")
        card = (await _open(page)).locator("[data-assignment]")
        await expect(card.get_by_role("link", name="отчёт")).to_have_attribute("href", target)
        await expect(card.locator("a")).to_have_count(1)
        await expect(card.locator("img")).to_have_count(0)
        await expect(card).not_to_contain_text("example.org")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_progress_survives_closing_and_reload(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    server = Server()
    try:
        await page.route("**/agents/assign", server.post)
        await page.route(re.compile(r"/agents/assignments"), server.get)
        await page.evaluate("location.hash='agents-live'")
        dialog = await _open(page)
        await dialog.get_by_label("Задача", exact=True).fill("Переведи доброе утро")
        server.lose = True
        send = dialog.get_by_role("button", name="Поручить", exact=True)
        await send.dblclick()
        await expect(dialog).to_contain_text("второе поручение не запустится")
        await send.click()
        card = dialog.locator("[data-assignment]")
        await expect(card).to_contain_text("Выполняется")
        await expect(send).to_be_disabled()
        # The lost answer was repeated with the same key.
        assert len(server.keys) == 2 and len(server.rows) == 1
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"assign-running-{width}")

        await dialog.get_by_role("button", name="Закрыть карточку").click()
        reads = server.reads
        await page.wait_for_timeout(4500)
        assert server.reads == reads  # a closed card does not poll
        dialog = await _open(page)
        await expect(card).to_contain_text("Выполняется")

        await page.reload()
        dialog = await _open(page)
        await expect(card).to_contain_text("Выполняется")
        row = server.rows[server.keys[0]]
        row.update(state="done", role="translator", tool="translate", reason="Нужен перевод", result="Good <img src=x>")
        await expect(card).to_contain_text("Good <img src=x>", timeout=9000)
        await expect(card).to_contain_text("Готово")
        await expect(card.locator("img")).to_have_count(0)
        await browser.shot(page, f"assign-done-{width}")
        reads = server.reads
        await page.wait_for_timeout(4500)
        assert server.reads == reads  # nothing runs, nothing is polled

        await dialog.get_by_label("Задача", exact=True).fill("Найди запись")
        await dialog.get_by_role("button", name="Поручить", exact=True).click()
        await expect(card).to_have_count(2)
        server.pushed = server.keys[-1]  # newer rows of agents pushed it out of the list: read by its number
        server.rows[server.keys[-1]].update(state="failed", error="Работа прервалась. Поручите ещё раз.")
        await expect(card.first).to_contain_text("Работа прервалась", timeout=9000)
        await expect(dialog.get_by_role("button", name="Поручить", exact=True)).to_be_enabled()
        await browser.shot(page, f"assign-failed-{width}")
        await page.evaluate("document.body.classList.toggle('dark')")
        await browser.shot(page, f"assign-failed-other-theme-{width}")
        assert await browser.no_sideways_scroll(page)
        assert [e for e in errors if "524" not in e] == []
    finally:
        await page.context.close()
