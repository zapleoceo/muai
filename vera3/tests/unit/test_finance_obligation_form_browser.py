"""Форма «Новое обязательство» (F7): долг с платежом в месяц остаётся долгом с остатком, план по нему конечен.

Ответы API подменены; запись и план на живом PostgreSQL — tests/integration/test_finance_obligations_plan_pg.py.
Данные — выдуманные.
"""
from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal

import pytest
import test_console_browser as browser
from vera_shared.finance.plan_rules import desired

chromium = browser.chromium
served = browser.served
pytestmark = pytest.mark.asyncio

REFUSED = "Событие не отмечено личным или недоступно. Основание можно написать в условиях."


@asynccontextmanager
async def _form(served, chromium, width: int, refuse_events: bool = False):
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    posted: list[dict] = []

    async def api(route) -> None:
        status, body = 200, {"items": [], "today": "2026-12-19"}
        if route.request.method == "POST":
            posted.append(route.request.post_data_json)
            refused = refuse_events and "event_ids" in posted[-1]
            status, body = (422, {"detail": REFUSED}) if refused else (201, {"ok": True, "id": 5, "created": True})
        await route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    await page.context.route(re.compile(r"/api/finance/obligations"), api)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Календарь", exact=True).click()
        await view.get_by_text("Долги и обязательства", exact=True).click()
        await view.get_by_role("button", name="Добавить", exact=True).click()
        yield page, view.get_by_role("region", name="Новое обязательство"), posted
        assert await browser.no_sideways_scroll(page)
        # Отказ 422 задан нарочно: Chromium пишет о нём в консоль, другого быть не должно.
        assert [e for e in errors if "status of 422" not in e] == []
    finally:
        await page.context.close()


async def _fill(form, values: dict[str, str]) -> None:
    for label, value in values.items():
        await form.get_by_label(label, exact=True).fill(value)


@pytest.mark.parametrize("width", [375, 1280])
async def test_debt_paid_monthly_keeps_total_and_remaining(served, chromium, width):
    async with _form(served, chromium, width) as (page, form, posted):
        await form.get_by_label("Кто кому", exact=True).select_option("owed_to_me")
        await _fill(form, {"Название": "Долг Ивана за лодку", "Сумма": "900", "Осталось": "500"})
        assert not await form.get_by_label("Платёж в месяц", exact=True).is_visible()
        await form.get_by_label("Каждый месяц", exact=True).check()
        await _fill(form, {"Платёж в месяц": "120", "Первый платёж": "2027-01-15"})
        await form.get_by_text("Платежей: 5, последний — 20 USD.", exact=True).wait_for()
        await browser.shot(page, f"finance-obligations-add-monthly-{width}")
        await form.get_by_role("button", name="Сохранить").click()
        await form.wait_for(state="detached")

        [body] = posted
        assert body.pop("origin_ref").startswith("owner:")
        assert body == {"direction": "owed_to_me", "kind": "debt", "title": "Долг Ивана за лодку", "currency": "USD",
                        "total_amount": "900", "remaining_amount": "500",
                        "schedule": {"period": "monthly", "day": 15, "start": "2027-01", "amount": "120"}}
        # Тело формы, разобранное правилом сервера, через год даёт те же пять платежей и ни одного лишнего.
        plan = desired(body["schedule"], Decimal(body["remaining_amount"]), date(2028, 1, 15))
        assert [s.amount for s in plan] == [120, 120, 120, 120, 20]


async def test_debt_without_total_is_refused_and_regular_payment_may_have_an_end(served, chromium):
    async with _form(served, chromium, 375) as (_, form, posted):
        await _fill(form, {"Название": "Уроки рисования"})
        await form.get_by_label("Каждый месяц", exact=True).check()
        await _fill(form, {"Платёж в месяц": "30", "Первый платёж": "2027-01-31"})
        await form.get_by_role("button", name="Сохранить").click()
        await form.get_by_text("Для долга укажите всю сумму", exact=False).wait_for()
        assert posted == []

        await form.get_by_label("Вид", exact=True).select_option("subscription")
        await form.get_by_text("Платежи без конца", exact=False).wait_for()
        await form.get_by_label("Последний месяц, если есть", exact=True).fill("2027-06")
        await form.get_by_text("Платежей: 6.", exact=True).wait_for()
        await form.get_by_role("button", name="Сохранить").click()
        await form.wait_for(state="detached")
        [body] = posted
        assert body.pop("origin_ref").startswith("owner:")
        assert body == {"direction": "i_owe", "kind": "subscription", "title": "Уроки рисования", "currency": "USD",
                        "schedule": {"period": "monthly", "day": 31, "start": "2027-01", "until": "2027-06",
                                     "amount": "30"}}


async def test_refused_event_keeps_the_form_and_can_be_dropped(served, chromium):
    async with _form(served, chromium, 375, refuse_events=True) as (_, form, posted):
        await _fill(form, {"Название": "Долг Ивану", "Сумма": "300"})
        await form.get_by_label("Номер события-основания", exact=True).fill("77")
        await form.get_by_role("button", name="Сохранить").click()
        await form.get_by_text(REFUSED, exact=True).wait_for()
        await form.get_by_label("Номер события-основания", exact=True).fill("")
        await _fill(form, {"Условия": "Договорились устно"})
        await form.get_by_role("button", name="Сохранить").click()
        await form.wait_for(state="detached")
        first, second = posted
        assert first["event_ids"] == [77] and "event_ids" not in second
        assert second["terms"] == "Договорились устно" and first["origin_ref"] == second["origin_ref"]


async def test_confirmed_subscription_uses_selected_account_and_estimated_amount(served, chromium):
    from dashboard.console.finance.account_identity import legacy_id
    from test_finance_calendar_month import journal

    await journal("synthetic-opening", kind="opening", title="Остаток", amount="100", account="Тестовый счёт",
                  currency="USD", day="2026-01-01")
    # Overview account options derive from posted movements; an opening balance alone is not an operation.
    await journal("synthetic-payment", kind="expense", title="Пробная операция", amount="1",
                  account="Тестовый счёт", currency="USD", day="2026-01-02")
    key = legacy_id("self", "USD", "Тестовый счёт")
    async with _form(served, chromium, 1280) as (_, form, posted):
        await form.get_by_label("Вид", exact=True).select_option("subscription")
        await _fill(form, {"Название": "Подписка", "Условия": "Подтверждено ежемесячно"})
        await form.get_by_label("Каждый месяц", exact=True).check()
        await _fill(form, {"Платёж в месяц": "12", "Первый платёж": "2027-01-15"})
        await form.get_by_label("Счёт прогноза", exact=True).select_option(key)
        await form.get_by_label("Сумма ориентировочная", exact=True).check()
        await form.get_by_role("button", name="Сохранить").click()
        await form.wait_for(state="detached")
        assert posted[0]["schedule"] == {"period": "monthly", "day": 15, "start": "2027-01", "amount": "12",
                                         "account_id": key, "estimate": True}
