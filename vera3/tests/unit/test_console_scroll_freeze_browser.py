"""Фоновое обновление большого экрана после прокрутки: быстро, без перерисовки прежних строк и не посреди прокрутки."""
from __future__ import annotations

import pytest
import test_console_browser as browser

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
MANY = 650
AT = "2026-12-31T18:00:00"


def _registrations(changed: str) -> list[dict]:
    return [{"reference": f"ref-{i}", "principal": "claude", "label": changed if i == 5 else f"Сессия {i}", "machine": "Acer",
             "runtime": "claude", "presence": "free", "status": "ready", "last_seen_at": AT, "connected": True} for i in range(MANY)]


async def _screen(chromium, served):
    page, problems = await browser.open_console(chromium, served, 1280)
    state = {"label": "Сессия 5"}

    async def overview(route) -> None:
        body = await (await route.fetch()).json()
        await route.fulfill(json={**body, "generated_at": AT, "registrations": _registrations(state["label"])})

    await page.route("**/api/overview", overview)
    await page.evaluate("location.hash = 'agents-live'")
    rows = browser.window(page, "team").locator(".ag-found")
    await rows.filter(has_text="Сессия 649").wait_for(state="attached")
    await page.wait_for_load_state("networkidle")
    return page, problems, rows, state


async def test_scrolled_list_is_restored_without_walking_the_whole_tree(served, chromium):
    page, problems, rows, _ = await _screen(chromium, served)
    spent = await page.evaluate("""async () => {
      const url = performance.getEntriesByType("resource").map((e) => e.name).find((n) => n.endsWith("/js/preserve.js"));
      const { preserve } = await import(url);
      const list = document.querySelector(".ag-directory-results"), root = list.closest("[data-view]");
      list.scrollTop = 900;
      await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
      const start = performance.now();
      preserve(root, () => {});
      return { ms: performance.now() - start, top: list.scrollTop, nodes: root.querySelectorAll("*").length };
    }""")
    assert spent["nodes"] > 5000 and spent["top"] == 900
    assert spent["ms"] < 1000  # прежний обход всего дерева занимал здесь больше десяти секунд
    assert not problems
    await page.context.close()


async def test_background_answer_changes_one_row_and_waits_for_the_scroll(served, chromium):
    page, problems, rows, state = await _screen(chromium, served)
    await page.evaluate("""() => {
      window.touched = new Set();
      const list = document.querySelector(".ag-directory-results");
      new MutationObserver((all) => { for (const m of all) {
        const row = (m.target.closest ? m.target : m.target.parentElement)?.closest(".ag-found");
        touched.add(row ? row.dataset.key : "list");
      } }).observe(list, { subtree: true, childList: true, characterData: true, attributes: true });
      window.lastScroll = 0; window.changedAt = 0;
      list.addEventListener("scroll", () => { lastScroll = performance.now(); });
      new MutationObserver(() => { if (!changedAt && list.textContent.includes("Новое имя")) changedAt = performance.now(); })
        .observe(list, { subtree: true, childList: true, characterData: true });
      window.rolling = setInterval(() => { list.scrollTop += 5; }, 30);
    }""")
    state["label"] = "Новое имя"
    async with page.expect_response("**/api/overview") as answered:
        await page.evaluate("""async () => {
          const load = (end) => import(performance.getEntriesByType("resource").map((e) => e.name).find((n) => n.endsWith(end)));
          (await load("/js/store.js")).invalidate();
          const now = Date.now;
          Date.now = () => now() + 31000;  // каталог перечитывается не чаще раза в 30 секунд
          (await load("/js/visible.js")).wakeShown("presence");
        }""")
    await (await answered.value).finished()
    await page.wait_for_timeout(700)
    assert await page.evaluate("changedAt") == 0  # список ещё едет под рукой
    top = await page.evaluate("clearInterval(rolling), document.querySelector('.ag-directory-results').scrollTop")
    await rows.filter(has_text="Новое имя").wait_for(state="attached")
    found = await page.evaluate("({ touched: [...touched], waited: changedAt - lastScroll, top: document.querySelector('.ag-directory-results').scrollTop })")
    assert found["waited"] >= 190 and abs(found["top"] - top) < 60
    assert len(found["touched"]) <= 2, found["touched"][:9]  # только переименованная строка
    assert not problems
    await page.context.close()
