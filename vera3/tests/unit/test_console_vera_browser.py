"""Раздел «Вера» в настоящем Chromium: от ввода владельца до результата на экране (часть R2).

Без Chromium тест пропускается; `CONSOLE_E2E=1` (отдельный job CI) делает пропуск ошибкой.
Данные синтетические, внешние сервисы (поиск, Slack) подменены в процессе.
"""
# ruff: noqa: F811
from __future__ import annotations

import asyncio
import contextlib
import re
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from dashboard.auth import OWNER_ID
from dashboard.events_service import EventsPage
from test_console_browser import (  # noqa: F401
    chromium,
    go,
    no_sideways_scroll,
    open_connector,
    open_console,
    served,
    shot,
    window,
)
from vera_shared.graph import repo
from vera_shared.hub.repo_agents import list_agents

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 19, 10, 0)
SECTIONS = ["vera-search", "vera-events", "vera-people", "vera-dupes", "vera-approvals",
            "vera-progress", "vera-connect"]
STATS = {"pending": 3, "error": 1, "dead": 0, "done": 9, "media_pending": 0, "media_backlog_left": 0,
         "media_backlog_total": 0, "vision_24h": 0, "triage_1h": 6, "triage_24h": 100, "ingest_1h": 4,
         "ingest_24h": 50, "per_source_1h": [("gmail", 4)], "sources_all": [("gmail", 12)]}
ROW = {"id": 41, "source": "gmail", "triage_status": "done", "importance": 5, "occurred_at": NOW, "account": "me",
       "content_text": "From: Анна <a@x.example>\nSubject: Счёт\n---\nОплатите счёт до пятницы", "metadata": {},
       "project": None, "content_extra": None, "triage_error": None}


def pane(page, section: str):
    return window(page, "vera").locator(f"[data-view='{section}']")


def office_pane(page, section: str):
    return window(page, "office").locator(f"[data-view='{section}']")


async def hub_status_of(page, rows: list[dict]) -> None:
    """Состояние хаба для экрана «Подключения» из тех же строк, что и ответ админки."""
    async def respond(route):
        connectors = [{"id": f"{r['project']}/{r['slug']}", **{key: r[key] for key in (
            "title", "enabled", "state", "login", "error")}} for r in rows]
        await route.fulfill(json={"categories": [{"id": "work", "title": "Работа", "connectors": connectors}]})

    await page.route("**/api/hub/status", respond)
    await page.reload()


async def no_stray_words(page) -> bool:
    """Нативный replaceChildren печатает false и null текстом; h() их пропускает."""
    return await page.evaluate("""() => {
      const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      while (walk.nextNode()) if (/^(false|null|undefined)$/.test(walk.currentNode.data.trim())) return false;
      return true;
    }""")


def filtered_get(response, path, **filters):
    url = httpx.URL(response.url)
    return (response.request.method == "GET" and url.path == "/console/api/vera/" + path
            and all(url.params.get(key) == value for key, value in filters.items()))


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
            patch("dashboard.console.vera.events.get_event_sources", AsyncMock(return_value=STATS["sources_all"])), \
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
            patch("dashboard.console.vera.events.get_event_sources", AsyncMock(return_value=STATS["sources_all"])), \
            patch("dashboard.console.vera.events.load_event_card", AsyncMock(return_value=(ROW, {}))):
        page, problems = await open_console(chromium, served, 1280)
        await go(page, "vera", "vera-events")
        view = pane(page, "vera-events")
        await view.get_by_role("button", name=re.compile("Анна")).click()
        await window(page, "vera").locator(".inspector").get_by_text("Оплатите счёт до пятницы").wait_for()
        await page.keyboard.press("Escape")
        await view.get_by_label("Источник").select_option("gmail")
        await view.get_by_label("Состояние").select_option("done")
        text = view.get_by_label("Текст", exact=True)
        async with page.expect_response(lambda r: filtered_get(r, "events", source="gmail", status="done", q="Счёт")):
            await text.fill("Счёт")
        async with page.expect_response(lambda r: filtered_get(r, "events", source="gmail", status="done", q="Счёт")):
            await window(page, "vera").get_by_role("button", name="Обновить раздел", exact=True).click()
        assert await text.input_value() == "Счёт"
        assert await view.get_by_label("Источник").input_value() == "gmail"
        assert await view.get_by_label("Состояние").input_value() == "done"
        assert any(call.args[1] == "gmail" for call in load.await_args_list)
        assert problems == []


async def test_approval_decision_reaches_the_service(served, chromium):
    row = SimpleNamespace(id=7, tool="hide_event", client="duet", created_at=NOW, target_id="41",
                          args={"reason": "дубль"}, after={"preview": {"source": "gmail", "excerpt": "Счёт"}})
    rows = {row.id: row}
    pending = AsyncMock(side_effect=lambda _: list(rows.values()))

    async def approve_row(ident: int) -> dict[str, bool]:
        del rows[ident]
        return {"ok": True}

    approve = AsyncMock(side_effect=approve_row)
    with patch("dashboard.console.vera.approvals.proposals.pending", pending), \
            patch("dashboard.console.vera.approvals.proposals.approve", approve), \
            patch("dashboard.console.vera.approvals.agent_memory.pending_agent_memories", AsyncMock(return_value=[])):
        page, problems = await open_console(chromium, served, 1280)
        await go(page, "vera", "vera-approvals")
        view = pane(page, "vera-approvals")
        await view.get_by_text("Событие №41 (gmail): Счёт").wait_for()
        assert await no_stray_words(page)
        await view.get_by_role("button", name="Подтвердить").click()
        await view.get_by_text("Ждущих решения нет").wait_for()
        approve.assert_awaited_once_with(7)
        assert problems == []


def _queue():
    """Очередь согласований в памяти: решённое из неё уходит, как из настоящей."""
    rows = {n: SimpleNamespace(id=n, tool="relationship_retire", client="duet", created_at=NOW, target_id=100 + n,
                               args={"reason": f"причина {n}"}, after={"preview": {
                                   "subject_entity_id": 1, "object_entity_id": 2, "predicate": "coworker_of",
                                   "fact": f"синтетический факт {n}"}})
            for n in (7, 8, 9)}
    memory = {41: SimpleNamespace(id=41, content_text="Кот Тест любит рыбу", occurred_at=NOW)}

    def decide(table):
        async def run(key, *_):
            if table is rows and key == 8:
                raise ValueError("relationship 108 not found")
            del table[key]
            return {"ok": True}
        return AsyncMock(side_effect=run)

    mocks = {"approve": decide(rows), "reject": decide(rows), "confirm": decide(memory)}
    patches = [
        patch("dashboard.console.vera.approvals.proposals.pending", AsyncMock(side_effect=lambda _: list(rows.values()))),
        patch("dashboard.console.vera.approvals.proposals.approve", mocks["approve"]),
        patch("dashboard.console.vera.approvals.proposals.reject", mocks["reject"]),
        patch("dashboard.console.vera.approvals.agent_memory.confirm_agent_memory", mocks["confirm"]),
        patch("dashboard.console.vera.approvals.agent_memory.pending_agent_memories",
              AsyncMock(side_effect=lambda _: list(memory.values()))),
    ]
    return rows, mocks, patches


@pytest.mark.parametrize("width", [375, 1280])
async def test_batch_approval_lists_the_choice_and_keeps_the_failed_one(served, chromium, width):
    rows, mocks, patches = _queue()
    with contextlib.ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        page, problems = await open_console(chromium, served, width)
        await go(page, "vera", "vera-approvals")
        view = pane(page, "vera-approvals")
        await view.get_by_label("Выбрать все (4)").check()
        await view.get_by_role("button", name="Подтвердить выбранные (4)").click()
        dialog = page.get_by_role("dialog", name="Подтвердить выбранные: 4?")
        for text in ("синтетический факт 7", "синтетический факт 8", "Причина: причина 9", "Кот Тест любит рыбу"):
            await dialog.get_by_text(text).wait_for()
        await shot(page, f"approvals-batch-{width}")
        await dialog.get_by_role("button", name="Отмена").click()
        await dialog.wait_for(state="detached")
        mocks["approve"].assert_not_awaited()
        mocks["confirm"].assert_not_awaited()

        await view.get_by_role("button", name="Подтвердить выбранные (4)").click()
        await dialog.get_by_role("button", name="Подтвердить 4").click()
        await view.get_by_text("предложение №8: Это предложение уже решено или не найдено").wait_for()
        await view.get_by_role("button", name="Подтвердить выбранные (1)").wait_for()
        assert [c.args[0] for c in mocks["approve"].await_args_list] == [7, 8, 9]
        assert [c.args[0] for c in mocks["confirm"].await_args_list] == [41]
        mocks["reject"].assert_not_awaited()
        assert list(rows) == [8]
        assert await view.get_by_label("Выбрать предложение №8").is_checked()
        await shot(page, f"approvals-batch-left-{width}")
        assert await no_sideways_scroll(page) and await no_stray_words(page)
        # Отказ сервиса — ожидаемый ответ 409, других сбоев на странице нет.
        assert [p for p in problems if "409" not in p] == []


async def test_batch_reject_touches_only_the_chosen(served, chromium):
    rows, mocks, patches = _queue()
    with contextlib.ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        page, problems = await open_console(chromium, served, 1280)
        await go(page, "vera", "vera-approvals")
        view = pane(page, "vera-approvals")
        await view.get_by_label("Выбрать предложение №7").check()
        await view.get_by_label("Выбрать предложение №9").check()
        await view.get_by_role("button", name="Отклонить выбранные (2)").click()
        dialog = page.get_by_role("dialog", name="Отклонить выбранные: 2?")
        assert await dialog.get_by_text("синтетический факт 8").count() == 0
        await dialog.get_by_role("button", name="Отклонить 2").click()
        await view.get_by_label("Выбрать все (2)").wait_for()
        assert [c.args[0] for c in mocks["reject"].await_args_list] == [7, 9]
        mocks["approve"].assert_not_awaited()
        assert list(rows) == [8]
        assert problems == []


@pytest.mark.parametrize("width", [375, 1280])
async def test_people_map_card_and_merge_preview(served, chromium, width):
    owner = await repo.upsert_entity(type="person", name="Lev Test", source="telegram", identifier=f"user:{OWNER_ID}")
    a = await repo.upsert_entity(type="person", name="Anna Test", source="telegram", identifier="user:1")
    b = await repo.upsert_entity(type="person", name="Anna T.", source="telegram", identifier="user:2")
    for other in (a, b):
        await repo.upsert_relationship(subject_entity_id=owner, object_entity_id=other, predicate="coworker_of",
                                       confidence=0.8)
    page, problems = await open_console(chromium, served, width)
    await go(page, "vera", "vera-people")
    view = pane(page, "vera-people")
    await view.locator(".vera-map-viewport[data-people='2'][data-still=yes]").wait_for()
    query = view.get_by_label("Найти человека")
    async with page.expect_response(lambda r: filtered_get(r, "people/search", q="Anna Test")):
        await query.fill("Anna Test")
    await query.press("Enter")
    await view.get_by_role("heading", name="Anna Test").wait_for()
    async with page.expect_response(lambda r: filtered_get(r, "people/map")):
        await window(page, "vera").get_by_role("button", name="Обновить раздел", exact=True).click()
    assert await query.input_value() == "Anna Test"
    async with page.expect_response(lambda r: filtered_get(r, "people/map", center=str(a))):
        await view.get_by_role("button", name="Показать круги общения").click()
    await view.get_by_role("heading", name="Anna Test", level=1).wait_for()
    assert await no_sideways_scroll(page)
    assert await no_stray_words(page)
    await view.get_by_role("button", name="Это тот же человек…").click()
    dialog = window(page, "vera").locator(".inspector")
    await dialog.get_by_label("Кого искать").fill("Anna T.")
    await dialog.get_by_role("button", name="Это он").first.click()
    await dialog.get_by_text("Останется главной").wait_for()
    if await dialog.get_by_text("Вольётся: Anna T.").count():
        await dialog.get_by_role("button", name="Поменять местами").click()
    await dialog.get_by_text("Вольётся: Anna Test").wait_for()
    assert await no_stray_words(page)
    await dialog.get_by_role("button", name="Объединить", exact=True).click()
    await dialog.get_by_text("Карточки объединены").wait_for()
    # Центр карты влился в другого: под диалогом (на телефоне он закрывает экран) снова карта владельца.
    await view.locator("h1", has_text="Люди").wait_for(state="attached")
    await view.locator(".vera-map-viewport[data-people='1']").wait_for(state="attached")
    await dialog.get_by_role("button", name="Вернуть", exact=True).click()
    await page.wait_for_function("() => document.querySelector('#toast')?.textContent === 'Возвращено'")
    assert all("404" in problem for problem in problems) and len(problems) <= 1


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
        await go(page, "office", "connectors")
        hub = office_pane(page, "connectors")
        await hub.get_by_text("Служебное", exact=True).click()
        clients = await open_connector(page, "clients")
        await clients.get_by_role("button", name="Добавить агента").click()
        dialog = window(page, "office").locator(".inspector")
        await dialog.get_by_label("Имя").fill("duet")
        assert await dialog.get_by_role("textbox").count() == 2  # имя и заметка, прав текстом нет
        await dialog.get_by_role("button", name="Сохранить").click()
        token = dialog.get_by_label("Токен")
        await token.wait_for()
        shown = await token.input_value()
        assert shown.startswith("vh_") or len(shown) > 20
        await dialog.get_by_role("button", name="Готово").click()
        access = office_pane(page, "agent-access")
        await access.get_by_role("heading", name="duet", exact=True).wait_for()
        assert shown not in await access.inner_text()
        assert [(a.name, a.allow) for a in await list_agents()] == [("duet", [])]
        await page.locator(".win[data-win='office'] [data-tab='connectors']").click()
        clients = await open_connector(page, "clients")
        await clients.get_by_text(shown[:9], exact=False).wait_for()
        assert shown not in await clients.inner_text() and shown not in await hub.inner_text()
        assert problems == []


async def test_hub_settings_manual_refresh_keeps_open_draft(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    reads = 0

    async def hub_admin(route):
        nonlocal reads
        reads += 1
        agents = [{"name": "Получено после обновления", "token_prefix": "fixture", "enabled": False}] if reads > 1 else []
        await route.fulfill(json={"upstreams": [], "agents": agents, "projects": []})

    try:
        await page.route("**/api/vera/hub/admin", hub_admin)
        await go(page, "office", "connectors")
        view = office_pane(page, "connectors")
        await view.get_by_text("Служебное", exact=True).click()
        dialog = window(page, "office").locator(".inspector")
        await (await open_connector(page, "clients")).get_by_role("button", name="Добавить агента", exact=True).click()
        name = dialog.get_by_label("Имя", exact=True)
        await name.fill("Набранный черновик")
        async with page.expect_response(lambda r: filtered_get(r, "hub/admin")):
            await window(page, "office").get_by_role("button", name="Обновить раздел", exact=True).click()
        assert await name.input_value() == "Набранный черновик"
        await page.keyboard.press("Escape")
        await dialog.get_by_text("Получено после обновления", exact=True).wait_for()
        assert not problems
    finally:
        await page.context.close()


async def test_duplicates_manual_refresh_keeps_selected_pair_and_primary_record(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    pairs = [{"a": 1, "b": 2, "kind": "username"}, {"a": 3, "b": 4, "kind": "email"}]
    reads = 0

    async def duplicates(route):
        nonlocal reads
        reads += 1
        await route.fulfill(json={"items": pairs if reads == 1 else list(reversed(pairs))})

    async def preview(route):
        params = httpx.URL(route.request.url).params
        ids = [int(params["a"]), int(params["b"])]
        people = [{"id": ident, "name": f"Лицо {ident}", "type": "person"} for ident in ids]
        await route.fulfill(json={"people": people, "keep": int(params.get("keep", ids[0])),
                                  "blockers": [], "dossiers": {},
                                  "counts": {"relationships_moved": 5, "inbox_items_moved": 2}})

    try:
        await page.route("**/api/vera/duplicates", duplicates)
        await page.route("**/api/vera/duplicates/pair?**", preview)
        await go(page, "vera", "vera-dupes")
        view = pane(page, "vera-dupes")
        await view.get_by_role("button", name="Пропустить", exact=True).click()
        await view.get_by_text("Лицо 3", exact=True).wait_for()
        await view.get_by_text("Переедет: связей: 5, входящих: 2").wait_for()
        assert await no_stray_words(page)
        async with page.expect_response(lambda r: filtered_get(r, "duplicates/pair", a="3", b="4", keep="4")):
            await view.get_by_role("button", name="Поменять местами", exact=True).click()
        async with (
            page.expect_response(lambda r: filtered_get(r, "duplicates")),
            page.expect_response(lambda r: filtered_get(r, "duplicates/pair", a="3", b="4", keep="4")),
        ):
            await window(page, "vera").get_by_role("button", name="Обновить раздел", exact=True).click()
        await view.get_by_text("1 из 2", exact=False).wait_for()
        await view.get_by_role("heading", name="Лицо 4", exact=True).wait_for()
        assert await view.locator(".vera-split h3").all_text_contents() == ["Лицо 4", "Лицо 3"]
        assert not problems
    finally:
        await page.context.close()


async def test_duplicate_decisions_save_in_background_and_retry_the_failed_pair(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    pairs = [{"a": n, "b": n + 1, "kind": "email"} for n in (1, 3, 5, 7)]
    saved, gate, fail_first = [], asyncio.Event(), {"on": True}

    async def duplicates(route):
        done = {(body["a"]) for _, body in saved}
        current = pairs + ([{"a": 9, "b": 10, "kind": "email"}] if 3 in done else [])
        await route.fulfill(json={"items": [
            {**pair, "suggestion_id": 999} if pair["a"] == 7 and 3 in done else pair
            for pair in current if pair["a"] not in done
        ]})

    async def preview(route):
        params = httpx.URL(route.request.url).params
        ids = [int(params["a"]), int(params["b"])]
        people = [{"id": i, "name": f"Лицо {i}", "type": "person"} for i in ids]
        await route.fulfill(json={"people": people, "keep": ids[0], "blockers": [], "dossiers": {}, "counts": None})

    async def decide(route):
        body = route.request.post_data_json
        await gate.wait()  # искусственно медленный сервер
        if body["a"] == 3 and fail_first["on"]:
            fail_first["on"] = False
            await route.fulfill(status=500, json={"detail": "Сервер не ответил"})
            return
        saved.append((route.request.url.rsplit("/", 1)[1], body))
        await route.fulfill(json={"ok": True})

    try:
        await page.route("**/api/vera/duplicates", duplicates)
        await page.route("**/api/vera/duplicates/pair?**", preview)
        await page.route("**/api/vera/duplicates/reject", decide)
        await go(page, "vera", "vera-dupes")
        view = pane(page, "vera-dupes")
        await view.get_by_text("Лицо 1", exact=True).wait_for()
        reject = view.get_by_role("button", name="Разные люди", exact=True)
        await reject.click()  # сервер молчит, а следующая карточка уже на экране
        await view.get_by_text("Лицо 3", exact=True).wait_for()
        await reject.evaluate("button => { button.click(); button.click(); }")  # оба клика по одной паре
        await view.get_by_text("Лицо 5", exact=True).wait_for()
        await reject.click()
        await view.get_by_text("Лицо 7", exact=True).wait_for()
        assert saved == []
        gate.set()
        await view.get_by_text("Не сохранено: Лицо 3 и Лицо 4", exact=False).wait_for()
        await view.get_by_text("Лицо 7", exact=True).wait_for()  # просмотр не заблокирован
        await view.get_by_role("button", name="Повторить", exact=True).click()
        await view.get_by_text("Не сохранено", exact=False).wait_for(state="detached")
        await view.get_by_text(re.compile(r"^1 из 2 ·")).wait_for()  # тихое обновление сохранило открытую пару
        async with page.expect_response(
            lambda response: response.url.endswith("/duplicates/reject") and response.request.post_data_json["a"] == 7
        ) as decision:
            await reject.click()
        assert (await decision.value).request.post_data_json["suggestion_id"] == 999
        await view.get_by_text("Лицо 9", exact=True).wait_for()
        assert sorted(body["a"] for _, body in saved) == [1, 3, 5, 7]
        assert problems == [
            "Failed to load resource: the server responded with a status of 500 (Internal Server Error)",
        ]
    finally:
        await page.context.close()


async def test_duplicate_stale_list_and_conflict_cannot_repeat_a_completed_decision(served, chromium):
    page, _ = await open_console(chromium, served, 1280)
    pairs = [{"a": n, "b": n + 1, "kind": "suggestion", "suggestion_id": 100 + n} for n in (1, 3, 5)]
    completed, submitted = set(), []
    save_first, save_second = asyncio.Event(), asyncio.Event()
    list_requested, answer_list = asyncio.Event(), asyncio.Event()
    delay_next_list = False

    async def duplicates(route):
        nonlocal delay_next_list
        snapshot = [pair for pair in pairs if pair["a"] not in completed]
        if delay_next_list:
            delay_next_list = False
            list_requested.set()
            await answer_list.wait()
        await route.fulfill(json={"items": snapshot})

    async def preview(route):
        params = httpx.URL(route.request.url).params
        ids = [int(params["a"]), int(params["b"])]
        people = [{"id": ident, "name": f"Лицо {ident}", "type": "person"} for ident in ids]
        await route.fulfill(json={"people": people, "keep": ids[0], "blockers": [], "dossiers": {}, "counts": None})

    async def decide(route):
        body = route.request.post_data_json
        submitted.append(body)
        if body["a"] in completed:
            await route.fulfill(status=409, json={"detail": "Это предложение уже решено"})
            return
        if body["a"] == 1:
            await save_first.wait()
            completed.add(1)
            await route.fulfill(json={"ok": True})
        else:
            await save_second.wait()
            completed.add(body["a"])
            await route.abort()

    try:
        await page.route("**/api/vera/duplicates", duplicates)
        await page.route("**/api/vera/duplicates/pair?**", preview)
        await page.route("**/api/vera/duplicates/reject", decide)
        await go(page, "vera", "vera-dupes")
        view = pane(page, "vera-dupes")
        reject = view.get_by_role("button", name="Разные люди", exact=True)
        for ident in (1, 3):
            await view.get_by_role("heading", name=f"Лицо {ident}", exact=True).wait_for()
            await reject.click()
        await view.get_by_role("heading", name="Лицо 5", exact=True).wait_for()

        delay_next_list = True
        await window(page, "vera").get_by_role("button", name="Обновить раздел", exact=True).click()
        await asyncio.wait_for(list_requested.wait(), timeout=8)
        save_first.set()
        await view.get_by_text("Сохраняю решений: 1", exact=True).wait_for()
        async with page.expect_response(lambda response: filtered_get(response, "duplicates")) as stale:
            answer_list.set()
        await (await stale.value).finished()
        await page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        await view.get_by_role("button", name="Пропустить", exact=True).click()
        await view.get_by_role("heading", name="Лицо 5", exact=True).wait_for()
        assert await view.get_by_text(re.compile(r"^1 из 1 ·")).is_visible()

        save_second.set()
        retry = view.get_by_role("button", name="Повторить", exact=True)
        await retry.click()
        await view.get_by_text("Сверьте решение: Лицо 3 и Лицо 4", exact=False).wait_for()
        assert await retry.count() == 0
        assert [body["suggestion_id"] for body in submitted] == [101, 103, 103]
        assert submitted[1] == submitted[2]
        await view.get_by_role("heading", name="Лицо 5", exact=True).wait_for()
    finally:
        answer_list.set()
        save_first.set()
        save_second.set()
        await page.context.close()


async def test_absent_blocks_leave_no_words_on_the_page(served, chromium):
    page, _ = await open_console(chromium, served, 1280)
    await page.route("**/api/vera/duplicates", lambda r: r.fulfill(json={"items": [{"a": 1, "b": 2, "kind": "email"}]}))
    await page.route("**/api/vera/duplicates/pair?**", lambda r: r.fulfill(status=409, json={"detail": "Пара устарела"}))
    await page.route("**/api/vera/search", lambda r: r.fulfill(json={"answer": "", "sources": [], "found": 0}))
    await go(page, "vera", "vera-dupes")
    await pane(page, "vera-dupes").get_by_text("Пара устарела").wait_for()
    assert await no_stray_words(page)
    await go(page, "vera", "vera-search")
    view = pane(page, "vera-search")
    await view.get_by_label("Вопрос").fill("Что с счётом?")
    await view.get_by_role("button", name="Спросить").click()
    await view.get_by_text("Ответа нет").wait_for()
    assert await no_stray_words(page)
    await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_hub_connector_browser_login(served, chromium, width):
    page, problems = await open_console(chromium, served, width)
    base = {"project": "vera", "transport": "http", "enabled": True, "personal_hub": True, "auth_kind": "oauth",
            "login": True, "timeout_s": 30, "max_concurrency": 4, "url": "https://mcp.example/mcp"}
    rows = [{**base, "id": 7, "slug": "cloudflare", "title": "Cloudflare", "state": "no_secret",
             "has_secret": False, "error": "нужно войти заново"},
            {**base, "id": 8, "slug": "keyed", "title": "С ключом", "state": "ok", "auth_kind": "bearer",
             "login": False, "has_secret": True, "error": ""}]
    asked = []

    async def hub_admin(route):
        await route.fulfill(json={"upstreams": rows, "agents": [], "projects": [{"key": "vera", "title": "Vera"}]})

    async def start(route):
        asked.append(route.request.post_data_json)
        await route.fulfill(json={"url": f"{served}/console/static/img/mark.svg?login"})

    try:
        await page.route("**/api/vera/hub/admin", hub_admin)
        await page.route("**/api/vera/hub/oauth/start", start)
        await hub_status_of(page, rows)
        await go(page, "office", "connectors")
        view = office_pane(page, "connectors")
        await view.locator("[data-key='vera/cloudflare']").get_by_text("Нужен вход", exact=True).wait_for()
        login = view.locator("[data-section='hub']").get_by_role("button", name=re.compile("^Войти"))
        assert await login.count() == 1  # только у коннектора со входом
        await shot(page, f"hub-login-{width}")
        assert await no_sideways_scroll(page) and await no_stray_words(page)
        async with page.context.expect_page() as opened:
            await login.click()
        tab = await opened.value
        await tab.wait_for_url("**/mark.svg?login")
        assert asked == [{"id": 7}] and await tab.evaluate("opener === null")
        dialog = await open_connector(page, "vera/cloudflare")
        await dialog.get_by_text("Нужно войти заново", exact=True).wait_for()
        await dialog.get_by_role("button", name="Войти через браузер", exact=True).wait_for()
        await dialog.get_by_role("button", name="Настроить", exact=True).click()
        dialog = window(page, "office").locator(".inspector")
        await dialog.locator("form").wait_for()
        await dialog.get_by_role("button", name="Войти через браузер", exact=True).wait_for()
        assert await dialog.get_by_label("Секрет", exact=True).count() == 0
        await shot(page, f"hub-login-card-{width}")
        assert await no_sideways_scroll(page) and problems == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_hub_connector_new_key_is_checked_and_erased_separately(served, chromium, width):
    page, problems = await open_console(chromium, served, width)
    row = {"id": 8, "project": "vera", "slug": "keyed", "title": "С ключом", "transport": "http", "enabled": True,
           "personal_hub": True, "auth_kind": "bearer", "login": False, "has_secret": True, "state": "ok", "error": "",
           "timeout_s": 30, "max_concurrency": 4, "url": "https://mcp.example/mcp"}
    calls = []
    lacks = "ключ верный, не хватает прав: user:read, account:read (HTTP 403)"

    async def hub_admin(route):
        await route.fulfill(json={"upstreams": [row], "agents": [], "projects": [{"key": "vera", "title": "Vera"}]})

    async def write(route):
        name, body = route.request.url.rsplit("/api/", 1)[1], route.request.post_data_json
        calls.append((name, body))
        if name == "hub/check":
            good = calls[-2][1]["secret"] == "good-key"
            row.update(state="ok" if good else "down", error="" if good else lacks)
        if name.endswith("forget"):
            row.update(has_secret=False, state="no_secret")
        await route.fulfill(json={"ok": True})

    try:
        await page.route("**/api/vera/hub/admin", hub_admin)
        for path in ("vera/hub/upstream", "vera/hub/upstream/forget", "hub/check"):
            await page.route(f"**/api/{path}", write)
        await hub_status_of(page, [row])
        await go(page, "office", "connectors")
        item = office_pane(page, "connectors").locator("[data-key='vera/keyed']")
        await (await open_connector(page, "vera/keyed")).get_by_role("button", name="Настроить", exact=True).click()
        dialog = window(page, "office").locator(".inspector")
        await dialog.get_by_label("Секрет", exact=True).wait_for()
        assert await dialog.get_by_role("checkbox").count() == 1  # только «Включён»
        for key, text in (("weak-key", f"Сохранено, но не работает: {lacks}."),
                          ("good-key", "Сохранено. Коннектор работает.")):
            await dialog.get_by_label("Секрет", exact=True).fill(key)
            await dialog.get_by_role("button", name="Сохранить", exact=True).click()
            await dialog.get_by_text(text, exact=True).wait_for()
            assert [name for name, _ in calls[-2:]] == ["vera/hub/upstream", "hub/check"]
            assert calls[-2][1]["secret"] == key and "clear_secret" not in calls[-2][1]
            await shot(page, f"hub-saved-{key}-{width}")
            assert await no_sideways_scroll(page) and await no_stray_words(page)
        await dialog.get_by_role("button", name="Удалить ключ", exact=True).click()
        await dialog.get_by_text("перестанет работать").wait_for()
        assert calls[-1][0] == "hub/check"  # до подтверждения ничего не стёрто
        await dialog.locator("button[type=submit]").click()
        await item.get_by_text("Нужен ключ", exact=True).wait_for()
        assert calls[-1] == ("vera/hub/upstream/forget", {"id": 8}) and problems == []
    finally:
        await page.context.close()


async def test_a_protected_pair_does_not_claim_that_nothing_moves(served, chromium):
    page, _ = await open_console(chromium, served, 1280)
    people = [{"id": n, "name": f"Лицо {n}", "type": "person"} for n in (1, 2)]
    await page.route("**/api/vera/duplicates", lambda r: r.fulfill(json={"items": [{"a": 1, "b": 2, "kind": "email"}]}))
    await page.route("**/api/vera/duplicates/pair?**", lambda r: r.fulfill(json={
        "people": people, "keep": 1, "counts": None, "blockers": ["защита"], "dossiers": {}, "would_be_refused": True}))
    await go(page, "vera", "vera-dupes")
    view = pane(page, "vera-dupes")
    await view.get_by_text("Защита не позволит объединить").wait_for()
    assert await view.get_by_text("Переедет").count() == 0
    assert await no_stray_words(page)
    await page.context.close()
