"""Экран «Обязательства» (F7): разделы, лента с плавающим сроком, правка владельца уходит в API и видна сразу.

Таблиц 101 в SQLite нет, поэтому ответы API обязательств подменяются; сами ответы проверяет
tests/integration/test_finance_obligations_owner_pg.py на живом PostgreSQL.
"""
from __future__ import annotations

import json
import re

import pytest
import test_console_browser as browser

chromium = browser.chromium
served = browser.served
pytestmark = pytest.mark.asyncio

THEIRS = {"id": 2, "direction": "owed_to_me", "kind": "salary", "title": "Зарплата", "currency": "USD",
          "total_amount": None, "remaining_amount": None, "terms": None, "status": "active", "edited": [],
          "next_id": 12, "next_due_on": None, "next_due_text": "крайний срок 28.12.2026", "next_amount": "917.31",
          "next_estimate": True}
FEED = {"today": "2026-12-19", "items": [
    {"id": 11, "obligation_id": 1, "title": "Долг Пете", "direction": "i_owe", "due_on": "2026-12-20",
     "due_text": None, "due_latest": None, "amount": "40", "amount_is_estimate": False, "currency": "USD",
     "status": "planned", "floating": False},
    {"id": 12, "obligation_id": 2, "title": "Зарплата", "direction": "owed_to_me", "due_on": None,
     "due_text": "крайний срок 28.12.2026", "due_latest": "2026-12-28", "amount": "917.31",
     "amount_is_estimate": True, "currency": "USD", "status": "planned", "floating": True}]}


@pytest.mark.parametrize(("width", "can_edit"), [(375, True), (1280, True), (375, False)])
async def test_obligations_screen_shows_feed_and_saves_owner_edit(served, chromium, width, can_edit):
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    posted: list[tuple[str, dict]] = []
    state = {"title": "Долг Пете", "edited": []}

    async def api(route) -> None:
        request = route.request
        if request.method == "POST":
            change = request.post_data_json
            posted.append((request.url.split("/api/finance")[1], change))
            state.update(title=change.get("title", state["title"]), edited=sorted(change))
            body: dict = {"ok": True}
        elif "/feed" in request.url:
            body = FEED
        elif "owed_to_me" in request.url:
            body = {"items": [{**THEIRS, "can_edit": can_edit}]}
        else:
            body = {"items": [{**THEIRS, "can_edit": can_edit, "id": 1, "direction": "i_owe",
                               "kind": "debt", "title": state["title"],
                               "remaining_amount": "40", "edited": state["edited"], "next_id": 11,
                               "next_due_on": "2026-12-20", "next_due_text": None, "next_amount": "40",
                               "next_estimate": False}]}
        await route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    await page.context.route(re.compile(r"/api/finance/obligations"), api)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        await view.get_by_role("button", name="Обязательства", exact=True).click()
        mine = view.get_by_role("region", name="Я должен")
        feed = view.get_by_role("region", name="Лента платежей")
        await mine.get_by_text("Долг Пете", exact=True).wait_for()
        assert "Осталось 40 USD" in await mine.inner_text()
        assert "≈ 917,31 USD" in await view.get_by_role("region", name="Мне должны").inner_text()
        floating = feed.locator(".fin-block").filter(has_text="Зарплата")
        assert "крайний срок 28.12.2026" in await floating.inner_text()
        assert "плавающий срок" in await floating.inner_text()
        texts = await feed.locator(".fin-block strong").all_inner_texts()
        assert texts == ["Долг Пете", "Зарплата"]
        await browser.shot(page, f"finance-obligations-{width}{'' if can_edit else '-read-only'}")

        if not can_edit:
            await view.get_by_text("Правка обязательств будет доступна после обновления хранилища.").wait_for()
            assert await mine.get_by_role("button", name="Изменить: Долг Пете").count() == 0
            assert await feed.get_by_role("button", name="Изменить платёж: Долг Пете").count() == 1
            assert await browser.no_sideways_scroll(page)
            assert not errors
            return

        await mine.get_by_role("button", name="Изменить: Долг Пете").click()
        await mine.get_by_label("Название", exact=True).fill("Долг Пете за ремонт")
        await mine.get_by_role("button", name="Сохранить").click()
        await mine.get_by_text("Долг Пете за ремонт", exact=True).wait_for()
        await mine.get_by_text("Изменено вами", exact=False).wait_for()
        assert posted == [("/obligations/1/edit", {"title": "Долг Пете за ремонт"})]
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_obligations_screen_adds_new_obligation_with_one_key(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    posted: list[tuple[str, dict]] = []
    created: list[dict] = []

    async def api(route) -> None:
        request, status = route.request, 200
        if request.method == "POST":
            posted.append((request.url.split("/api/finance")[1], request.post_data_json))
            if len(posted) == 1:  # первый ответ — сбой: форма остаётся, повтор идёт с тем же ключом
                status, body = 500, {"detail": "Не удалось сохранить, попробуйте ещё раз"}
            else:
                created.append({**THEIRS, "can_edit": True, "id": 5, "direction": "i_owe", "kind": "debt",
                                "source": "owner", "title": "Долг Ивану", "total_amount": "300",
                                "remaining_amount": "200", "next_id": None, "next_due_text": None,
                                "next_amount": None, "next_estimate": False})
                status, body = 201, {"ok": True, "id": 5, "created": True}
        elif "/feed" in request.url:
            body = FEED
        elif "owed_to_me" in request.url:
            body = {"items": [{**THEIRS, "can_edit": True}]}
        else:
            body = {"items": created}
        await route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    await page.context.route(re.compile(r"/api/finance/obligations"), api)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        await view.get_by_role("button", name="Обязательства", exact=True).click()
        await view.get_by_role("button", name="Добавить", exact=True).click()
        new = view.get_by_role("region", name="Новое обязательство")
        await new.get_by_label("Название", exact=True).fill("Долг Ивану")
        await new.get_by_label("Сумма", exact=True).fill("300")
        await new.get_by_label("Осталось", exact=True).fill("200")
        await new.get_by_label("Когда платить", exact=True).fill("2027-01-15")
        await new.get_by_role("button", name="Сохранить").click()
        await new.get_by_text("Не удалось сохранить, попробуйте ещё раз").wait_for()
        await browser.shot(page, f"finance-obligations-add-{width}")
        await new.get_by_role("button", name="Сохранить").click()
        mine = view.get_by_role("region", name="Я должен")
        await mine.get_by_text("Долг Ивану", exact=True).wait_for()
        await mine.get_by_text("Добавлено вами", exact=False).wait_for()
        assert await view.get_by_role("region", name="Новое обязательство").count() == 0
        assert [path for path, _ in posted] == ["/obligations", "/obligations"]
        first, second = (body for _, body in posted)
        assert first == second and first.pop("origin_ref").startswith("owner:")
        assert first == {"direction": "i_owe", "kind": "debt", "title": "Долг Ивану", "currency": "USD",
                         "total_amount": "300", "remaining_amount": "200",
                         "schedule": {"period": "once", "due_on": "2027-01-15", "amount": "200"}}
        assert await browser.no_sideways_scroll(page)
        # Сбой первого сохранения задан нарочно: Chromium пишет о нём в консоль, другого быть не должно.
        assert [e for e in errors if "status of 500" not in e] == []
    finally:
        await page.context.close()
