"""Chromium 320/1280: опрос участников групп в «Дублях» и параметры развёртывания в «Оповещениях и очереди»."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import test_console_browser as browser
from dashboard.console.vera import deploy_params, duplicates
from dashboard.roster_sync import RosterSyncUnavailable
from test_console_browser import no_sideways_scroll, open_console, shot, window
from test_console_vera_browser import pane as section

served = browser.served
chromium = browser.chromium
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("width", [320, 1280])]


async def test_roster_sync_asks_first_and_shows_the_result(served, chromium, monkeypatch, width):
    monkeypatch.setitem(browser.WIDTHS, 320, 680)
    start = AsyncMock(return_value={"started": True, "last": {"chats": 12, "people": 340, "errors": 0, "skipped": 1}})
    monkeypatch.setattr(duplicates, "start_roster_sync", start)
    monkeypatch.setattr(duplicates, "load_queue", AsyncMock(return_value=[]))
    page, problems = await open_console(chromium, served, width, "#vera-dupes")
    pane, card = section(page, "vera-dupes"), window(page, "vera").locator(".inspector")
    ask = pane.get_by_role("button", name="Подтянуть участников групп")
    await ask.click()
    await card.get_by_role("button", name="Запустить опрос").wait_for()
    await shot(page, f"roster-ask-{width}")
    await card.get_by_role("button", name="Отмена").click()
    start.assert_not_awaited()
    await ask.click()
    await card.get_by_role("button", name="Запустить опрос").click()
    await pane.get_by_text("Прошлый опрос: групп 12, людей 340, ошибок 0").wait_for()
    start.assert_awaited_once()
    assert await no_sideways_scroll(page) and problems == []
    await shot(page, f"roster-done-{width}")
    start.side_effect = RosterSyncUnavailable()
    await ask.click()
    await card.get_by_role("button", name="Запустить опрос").click()
    await card.get_by_text("Опрос не запущен: приём Telegram сейчас не отвечает").wait_for()
    await page.context.close()


async def test_deploy_params_are_shown_read_only(served, chromium, monkeypatch, width):
    monkeypatch.setitem(browser.WIDTHS, 320, 680)
    for name, value in (("BRAIN_TRIAGE_REPLICAS", "2"), ("TRIAGE_CONCURRENCY", "10"), ("TRIAGE_BATCH_SIZE", "16"),
                        ("TRIAGE_POLL_INTERVAL_S", "5"), ("GMAIL_POLL_S", "10"), ("VERA_DAILY_GLOBAL_CAP_USD", "2.0")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(deploy_params, "get_settings_values", AsyncMock(return_value={
        "triage_backlog_warn": "5000", "triage_backlog_huge": "10000", "cluster_label_deadline_s": "240",
        "cluster_label_retries": "2", "media_min_own_messages": "5"}))
    monkeypatch.setitem(browser.STUDIO, "settings", [
        {"key": "monitor_ok_streak", "label": "Успешных проверок до отбоя", "value": "3", "unit": "", "kind": "int",
         "default": "3"}])
    page, problems = await open_console(chromium, served, width, "#processing")
    block = window(page, "vera").locator(".control-group", has=page.get_by_role("heading", name="Параметры развёртывания"))
    await block.get_by_text("GMAIL_POLL_S", exact=True).wait_for()
    assert await block.locator(".control-row").count() == 12
    assert await block.locator("button, input, select").count() == 0
    assert "Не задано" in await block.locator(".control-row", has_text="GRAPH_HUB_PERCENTILE").inner_text()
    await block.get_by_role("heading").scroll_into_view_if_needed()
    assert await no_sideways_scroll(page) and problems == []
    await shot(page, f"params-{width}")
    await block.locator(".control-row").last.scroll_into_view_if_needed()
    await shot(page, f"params-end-{width}")
    await page.context.close()
