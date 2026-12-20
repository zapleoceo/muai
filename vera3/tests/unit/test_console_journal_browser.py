"""Journal navigation and reversal use real DOM and synthetic edits."""
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.db.models_mcp import McpAuditRow

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_journal_link_and_undo(served, chromium, width):
    from dashboard.console.vera import journal

    row = McpAuditRow(id=41, client="test", target_kind="entity", target_id=1,
                      tool="rename_entity", status="applied", created_at=datetime(2026, 12, 19),
                      before={"name": "A & B"}, after={"name": "<script>hidden</script>"})
    with patch.object(journal, "get_session") as db, patch.object(
        journal, "undo_entry", AsyncMock(return_value={"audit_id": 42}),
    ) as undo:
        from unittest.mock import MagicMock
        session = db.return_value.__aenter__.return_value
        session.scalars = AsyncMock(return_value=MagicMock(all=lambda: [row]))
        page, problems = await browser.open_console(chromium, served, width)
        try:
            await browser.go(page, "vera", "vera-journal")
            panel = browser.window(page, "vera").locator("[data-view=vera-journal]")
            await expect(panel.get_by_text("Переименование: A & B → <script>hidden</script>")).to_be_visible()
            await panel.get_by_text("№41").click()
            await expect(panel.get_by_text("Все правки")).to_be_visible()
            await page.wait_for_url("**/#vera-journal:41", timeout=3500)
            await panel.get_by_text("Вернуть").click()
            await expect(panel.get_by_text("№42")).to_be_visible()
            undo.assert_awaited_once_with(session, 41, "console", force=False)
            await panel.get_by_text("Все правки").click()
            await expect(panel.get_by_text("Все правки")).to_be_hidden()
            assert await browser.no_sideways_scroll(page)
            assert not problems
        finally:
            await page.context.close()
