"""Chromium 320/1280: опрос участников групп в «Дублях» и параметры развёртывания в «Оповещениях и очереди»."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
import test_console_browser as browser
from dashboard.console.vera import deploy_params, duplicates
from dashboard.roster_sync import RosterSyncUnavailable
from test_console_browser import no_sideways_scroll, open_console, shot, window
from test_console_lost_tools import GOOD, _userbot
from test_console_vera_browser import pane as section

served = browser.served
chromium = browser.chromium
pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize("width", [320, 1280])]


async def test_roster_sync_asks_first_and_shows_the_result(served, chromium, monkeypatch, width):
    monkeypatch.setitem(browser.WIDTHS, 320, 680)
    start = AsyncMock(return_value={"started": True, "last": {"chats": 12, "people": 340, "errors": 0, "skipped": 1,
                                                               "finished_at": GOOD["finished_at"]}})
    monkeypatch.setattr(duplicates, "start_roster_sync", start)
    status = AsyncMock(return_value={"running": False, "last": {"chats": 13, "people": 355, "errors": 0, "skipped": 0,
                                                                 "finished_at": GOOD["finished_at"]}})
    monkeypatch.setattr(duplicates, "roster_sync_status", status)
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
    await pane.get_by_text("групп 12, людей 340, ошибок 0").wait_for()
    start.assert_awaited_once()
    assert await no_sideways_scroll(page) and problems == []
    await shot(page, f"roster-done-{width}")
    await pane.get_by_role("button", name="Состояние опроса").click()
    await pane.get_by_text("групп 13, людей 355").wait_for()
    status.assert_awaited_once()
    start.assert_awaited_once()
    assert await no_sideways_scroll(page) and problems == []
    await page.wait_for_timeout(600)
    await shot(page, f"roster-status-{width}")
    start.side_effect = RosterSyncUnavailable()
    await ask.click()
    await card.get_by_role("button", name="Запустить опрос").click()
    await card.get_by_text("Запуск опроса не подтверждён: приём Telegram не дал понятного ответа").wait_for()
    await page.context.close()


@pytest.mark.parametrize("reply", [
    pytest.param({"running": False, "last": None}, id="no-data"),
    pytest.param({"running": False, "last": {
        **GOOD, "finished_at": (datetime.now(UTC) - timedelta(hours=25)).isoformat()}}, id="stale"),
    pytest.param({"running": False, "last": {"chats": 0, "people": 0}}, id="partial"),
    pytest.param(httpx.ConnectError("down"), id="source-error"),
])
async def test_roster_status_without_facts_is_unknown(served, chromium, monkeypatch, width, reply):
    monkeypatch.setitem(browser.WIDTHS, 320, 680)
    seen = _userbot(monkeypatch, reply if isinstance(reply, Exception) else httpx.Response(200, json=reply))
    monkeypatch.setattr(duplicates, "load_queue", AsyncMock(return_value=[]))
    page, _ = await open_console(chromium, served, width, "#vera-dupes")
    pane = section(page, "vera-dupes")
    await pane.get_by_role("button", name="Состояние опроса").click()
    note = pane.get_by_role("status").filter(has_text="опрос")
    await note.wait_for()
    text = (await note.inner_text()).lower()
    assert "неизвестно" in text and "готово" not in text and not any(c.isdigit() for c in text), text
    assert [r.method for r in seen] == ["GET"]
    assert await no_sideways_scroll(page)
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
    await block.locator(".control-row[title=GMAIL_POLL_S]").wait_for()
    assert not await block.get_by_text("GMAIL_POLL_S").is_visible()
    assert await block.locator(".control-row").count() == 12
    assert await block.locator("button, input, select").count() == 0
    assert "Не задано" in await block.locator(".control-row[title=GRAPH_HUB_PERCENTILE]").inner_text()
    await block.get_by_role("heading").scroll_into_view_if_needed()
    assert await no_sideways_scroll(page) and problems == []
    await shot(page, f"params-{width}")
    await block.locator(".control-row").last.scroll_into_view_if_needed()
    await shot(page, f"params-end-{width}")
    await page.context.close()


async def test_registration_archive_is_switched_in_alerts_and_queue(served, chromium, monkeypatch, width):
    monkeypatch.setitem(browser.WIDTHS, 320, 680)
    monkeypatch.setattr(deploy_params, "get_settings_values", AsyncMock(return_value={
        "triage_backlog_warn": "5000", "triage_backlog_huge": "10000", "cluster_label_deadline_s": "240",
        "cluster_label_retries": "2", "media_min_own_messages": "5"}))
    monkeypatch.setitem(browser.STUDIO, "settings", [
        {"key": "registration_archive", "label": "Архив", "value": "0", "unit": "", "kind": "int", "default": "0"}])
    page, problems = await open_console(chromium, served, width, "#processing")
    sent = []

    async def save(route):
        sent.append(route.request.post_data_json)
        await route.fulfill(json={"ok": True})

    await page.route("**/studio/settings/registration_archive", save)
    row = window(page, "vera").get_by_role("button", name="Архив неактивных регистраций")
    await row.get_by_text("Выключен", exact=True).wait_for()
    await row.click()
    card = window(page, "vera").locator(".inspector")
    field = card.locator("select")
    assert await field.locator("option").all_inner_texts() == ["Выключен", "Одна проверочная пачка", "Раз в час"]
    await shot(page, f"registration-archive-{width}")
    await field.select_option("1")
    await card.get_by_role("button", name="Применить").click()
    await page.get_by_text("Настройка изменена").wait_for()
    assert sent == [{"value": 1}]
    assert await no_sideways_scroll(page) and problems == []
    await page.context.close()
