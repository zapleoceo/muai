"""Раздел «Вера» в настоящем Chromium: от ввода владельца до результата на экране (часть R2).

Без Chromium тест пропускается; `CONSOLE_E2E=1` (отдельный job CI) делает пропуск ошибкой.
Данные синтетические, внешние сервисы (поиск, Slack) подменены в процессе.
"""
# ruff: noqa: F811
from __future__ import annotations

import re
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from dashboard.events_service import EventsPage
from test_console_browser import (  # noqa: F401
    chromium,
    go,
    no_sideways_scroll,
    open_console,
    served,
    window,
)
from vera_shared.graph import repo
from vera_shared.hub.repo_agents import list_agents

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 19, 10, 0)
SECTIONS = ["vera-search", "vera-events", "vera-people", "vera-dupes", "vera-approvals",
            "vera-progress", "vera-connect", "vera-hub-edit"]
STATS = {"pending": 3, "error": 1, "dead": 0, "done": 9, "media_pending": 0, "media_backlog_left": 0,
         "media_backlog_total": 0, "vision_24h": 0, "triage_1h": 6, "triage_24h": 100, "ingest_1h": 4,
         "ingest_24h": 50, "per_source_1h": [("gmail", 4)], "sources_all": [("gmail", 12)]}
ROW = {"id": 41, "source": "gmail", "triage_status": "done", "importance": 5, "occurred_at": NOW, "account": "me",
       "content_text": "From: Анна <a@x.example>\nSubject: Счёт\n---\nОплатите счёт до пятницы", "metadata": {},
       "project": None, "content_extra": None, "triage_error": None}


def pane(page, section: str):
    return window(page, "vera").locator(f"[data-view='{section}']")


class FakeSearch:
    def __init__(self, *args, **kwargs): ...
    async def __aenter__(self): return self
    async def __aexit__(self, *args): return False

    async def post(self, *args, **kwargs):
        return httpx.Response(200, json={"answer": "Счёт нужно оплатить до пятницы.", "provider": "p", "cost_usd": 0.01,
                                         "results": [{"event_id": 41, "source": "gmail", "occurred_at": "2026-12-19T10:00:00",
                                                      "content_preview": ROW["content_text"]}]})


@pytest.mark.parametrize("width", [375, 1280])
async def test_vera_sections_open_without_errors(served, chromium, width):
    with patch("dashboard.console.vera.events.load_events_page", AsyncMock(return_value=EventsPage([ROW], False, False))), \
            patch("dashboard.console.vera.events.get_stats", AsyncMock(return_value=STATS)), \
            patch("dashboard.console.vera.progress.get_stats", AsyncMock(return_value=STATS)):
        page, problems = await open_console(chromium, served, width)
        for section in SECTIONS:
            await go(page, "vera", section)
            await pane(page, section).locator("h1").first.wait_for()
            content = window(page, "vera").locator(".content")
            assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2"), section
        assert await no_sideways_scroll(page)
        assert problems == []


async def test_search_to_event_window(served, chromium, monkeypatch):
    monkeypatch.setattr("dashboard.console.vera.search._client", FakeSearch)
    with patch("dashboard.console.vera.events.load_event_card", AsyncMock(return_value=(ROW, {}))):
        page, problems = await open_console(chromium, served, 1280)
        await go(page, "vera", "vera-search")
        view = pane(page, "vera-search")
        await view.get_by_label("Вопрос").fill("Что с счётом?")
        await view.get_by_role("button", name="Спросить").click()
        await view.get_by_text("Счёт нужно оплатить до пятницы.").wait_for()
        await view.get_by_role("button", name=re.compile("Счёт")).click()
        card = window(page, "vera").locator(".inspector")
        await card.get_by_text("Оплатите счёт до пятницы").wait_for()
        assert problems == []


async def test_events_list_filter_and_window(served, chromium):
    load = AsyncMock(return_value=EventsPage([ROW], False, False))
    with patch("dashboard.console.vera.events.load_events_page", load), \
            patch("dashboard.console.vera.events.get_stats", AsyncMock(return_value=STATS)), \
            patch("dashboard.console.vera.events.load_event_card", AsyncMock(return_value=(ROW, {}))):
        page, problems = await open_console(chromium, served, 1280)
        await go(page, "vera", "vera-events")
        view = pane(page, "vera-events")
        await view.get_by_role("button", name=re.compile("Анна")).click()
        await window(page, "vera").locator(".inspector").get_by_text("Оплатите счёт до пятницы").wait_for()
        await page.keyboard.press("Escape")
        await view.get_by_label("Источник").select_option("gmail")
        await page.wait_for_function("() => true")
        assert any(call.args[1] == "gmail" for call in load.await_args_list)
        assert problems == []


async def test_approval_decision_reaches_the_service(served, chromium):
    row = SimpleNamespace(id=7, tool="hide_event", client="duet", created_at=NOW, target_id="41",
                          args={"reason": "дубль"}, after={"preview": {"source": "gmail", "excerpt": "Счёт"}})
    pending = AsyncMock(side_effect=[[row], []])
    approve = AsyncMock(return_value={"ok": True})
    with patch("dashboard.console.vera.approvals.proposals.pending", pending), \
            patch("dashboard.console.vera.approvals.proposals.approve", approve), \
            patch("dashboard.console.vera.approvals.agent_memory.pending_agent_memories", AsyncMock(return_value=[])):
        page, problems = await open_console(chromium, served, 1280)
        await go(page, "vera", "vera-approvals")
        view = pane(page, "vera-approvals")
        await view.get_by_text("Событие №41 (gmail): Счёт").wait_for()
        await view.get_by_role("button", name="Подтвердить").click()
        await view.get_by_text("Ждущих решения нет").wait_for()
        approve.assert_awaited_once_with(7)
        assert problems == []


async def test_people_graph_card_and_merge_preview(served, chromium):
    a = await repo.upsert_entity(type="person", name="Anna Test", source="telegram", identifier="user:1")
    b = await repo.upsert_entity(type="person", name="Anna T.", source="telegram", identifier="user:2")
    c = await repo.upsert_entity(type="person", name="Boris Test", source="telegram", identifier="user:3")
    for subject in (a, b):
        await repo.upsert_relationship(subject_entity_id=subject, object_entity_id=c, predicate="works_with", confidence=0.8)
    page, problems = await open_console(chromium, served, 1280)
    await go(page, "vera", "vera-people")
    view = pane(page, "vera-people")
    await view.get_by_label("Сколько связей показывать").select_option("1")
    await view.get_by_role("button", name="Anna Test").click()
    await view.get_by_role("heading", name="Anna Test").wait_for()
    await view.get_by_role("button", name="Это тот же человек…").click()
    dialog = window(page, "vera").locator(".inspector")
    await dialog.get_by_label("Кого искать").fill("Anna T.")
    await dialog.get_by_role("button", name="Это он").first.click()
    await dialog.get_by_text("Останется главной").wait_for()
    await dialog.get_by_role("button", name="Объединить", exact=True).click()
    await dialog.get_by_text("Карточки объединены").wait_for()
    await dialog.get_by_role("button", name="Вернуть").click()
    await page.wait_for_function("() => document.querySelector('#toast')?.textContent === 'Возвращено'")
    assert problems == []


async def test_progress_pause_and_hub_agent_token(served, chromium, monkeypatch):
    monkeypatch.setenv("HUB_SECRET_KEY", "0" * 43 + "=")
    from hub_support import HUB_KEY
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    with patch("dashboard.console.vera.progress.get_stats", AsyncMock(return_value=STATS)):
        page, problems = await open_console(chromium, served, 1280)
        await go(page, "vera", "vera-progress")
        view = pane(page, "vera-progress")
        await view.get_by_text("Разбор идёт").wait_for()
        await view.get_by_text("в очереди", exact=False).first.wait_for()
        await go(page, "vera", "vera-hub-edit")
        hub = pane(page, "vera-hub-edit")
        await hub.get_by_role("button", name="Добавить агента").click()
        dialog = window(page, "vera").locator(".inspector")
        await dialog.get_by_label("Имя").fill("duet")
        await dialog.get_by_label("Разрешённые серверы через запятую").fill("aib")
        await dialog.get_by_role("button", name="Сохранить").click()
        token = dialog.get_by_label("Токен")
        await token.wait_for()
        shown = await token.input_value()
        assert shown.startswith("vh_") or len(shown) > 20
        await dialog.get_by_role("button", name="Готово").click()
        await hub.get_by_text(shown[:9], exact=False).wait_for()
        assert shown not in await hub.inner_text()
        assert [a.name for a in await list_agents()] == ["duet"]
        assert problems == []
