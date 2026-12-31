"""Владелец проверяет источники и ведёт личный журнал в рабочем окне."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import test_console_browser as browser
from dashboard.console import studio_broker
from dashboard.console.finance import api, ledger, mono_sync
from dashboard.console.studio_team import state as st
from finance_feed_schema import empty_feed
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

chromium = browser.chromium
served = browser.served
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("width", [375, 1280])
@pytest.mark.parametrize("utc_month_started", [True, False])
async def test_finance_review_and_accounting(
    served, chromium, monkeypatch, width, utc_month_started,
):
    first = ledger.today().replace(day=1)
    broker_day = first if utc_month_started else first - timedelta(days=1)

    class BrokerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(broker_day, datetime.min.time(), tzinfo=UTC)

    monkeypatch.setattr(api, "datetime", BrokerClock)
    async def fake(**kwargs):
        return {"total": {"cost_usd": 0.25, "calls": 8}}

    monkeypatch.setattr(studio_broker, "usage", fake)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    async with get_session() as db:
        db.add(EventRow(source="gmail", project="personal", account="fixture", source_event_id="receipt", occurred_at=utc_naive_now(),
                        content_text="Списано 10.50 USD за кофе", triage_status="done"))
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    page.set_default_timeout(8000)
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        await view.get_by_text("На проверку · 1", exact=True).wait_for()
        assert "10,5 USD" in await view.locator(".fin-metric").inner_text()
        assert await view.locator("progress").count() == 1
        await browser.shot(page, f"finance-source-{width}")
        await view.get_by_role("button", name="Проверка", exact=True).click()
        await view.get_by_text("Проверить", exact=True).click()
        await view.get_by_label("Название", exact=True).fill("Кофе <b>без HTML</b>")
        await view.get_by_label("Счёт", exact=True).fill("Карта")
        await view.get_by_label("Плательщик", exact=True).select_option("self")
        await view.get_by_label("Владелец счёта", exact=True).select_option("self")
        await view.get_by_label("Категория", exact=True).fill("Кафе")
        await view.get_by_text("Подтвердить запись").click()
        await view.get_by_text("Кофе <b>без HTML</b>").wait_for()
        await view.get_by_text("+ Запись").click()
        await view.get_by_label("Название", exact=True).fill("Поступление")
        await view.get_by_label("Тип", exact=True).select_option("income")
        await view.get_by_label("Сумма", exact=True).fill("50,50")
        await view.get_by_label("Счёт", exact=True).fill("Карта")
        await view.get_by_label("Плательщик", exact=True).select_option("self")
        await view.get_by_label("Владелец счёта", exact=True).select_option("self")
        await view.get_by_text("Сохранить").click()
        await view.get_by_text("Обзор", exact=True).click()
        if not utc_month_started:
            await view.get_by_text("Месяц ещё не начался по UTC", exact=True).wait_for()
            assert await view.get_by_text("AIbroker · Вера", exact=True).count() == 0
        else:
            await view.get_by_text("AIbroker · Вера", exact=True).wait_for()
        assert "40 USD" in await view.locator(".fin-metric.total").inner_text()
        await browser.shot(page, f"finance-overview-{width}")
        await view.get_by_role("button", name="Баланс и история", exact=True).click()
        await view.get_by_role("button", name="Календарь", exact=True).click()
        await view.get_by_text("Запланировать", exact=True).click()
        await view.get_by_label("Название", exact=True).fill("Вода")
        await view.get_by_label("Сумма", exact=True).fill("15")
        await view.get_by_text("Сохранить").click()
        await view.get_by_text("Вода", exact=True).wait_for()
        await browser.shot(page, f"finance-calendar-{width}")
        assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


async def test_background_pause_and_automatic_followup(served, chromium, monkeypatch):
    async def fake(**kwargs):
        return {"total": {"cost_usd": 0}}

    monkeypatch.setattr(studio_broker, "usage", fake)
    page, errors = await browser.open_console(chromium, served, 375, "#tasks")
    seen = []

    async def batch(route):
        seen.append(route.request.url)
        item = {"id": "evt-1-0", "day": "2026-01-01", "source": "Вера", "kind": "expense",
                "currency": "USD", "amount": "1", "title": "Чек"}
        if len(seen) == 1:
            await page.evaluate("document.querySelector('.fin-page').hidden=true")
        await route.fulfill(json={"items": [item, {**item, "id": f"evt-{10+len(seen)}-0"}],
                                  "next": str(30-len(seen)) if len(seen) < 3 else None, "channels": []})

    try:
        await page.route("**/api/finance/suggestions?**", batch)
        await page.evaluate("location.hash='finance'")
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Ручной журнал и исключения", include_hidden=True).evaluate("(button)=>button.click()")
        await view.get_by_text("На проверку · 2 +", exact=True).wait_for(state="attached", timeout=6000)
        assert len(seen) == 1
        await view.evaluate("el => el.hidden=false")
        await view.get_by_text("На проверку · 4", exact=True).wait_for(timeout=6000)
        assert len(set(seen)) == len(seen) == 3
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_budget_on_team_and_finance(served, chromium, monkeypatch, width):
    from datetime import timedelta
    from uuid import uuid4

    from dashboard.console.finance import ledger
    from dashboard.console.studio_team import state as st

    async def fake(**kwargs):
        return {"total": {"cost_usd": 0}}

    monkeypatch.setattr(studio_broker, "usage", fake)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    first = ledger.today().replace(day=1)
    previous = (first - timedelta(days=1)).replace(day=1)
    for kind, amount, day, label in [
        ("budget", "100", first, "На месяц"), ("expense", "30", previous, "Связь"),
        ("expense", "30", first, "Связь"), ("income", "70", first, "Зачисление"),
        ("bill", "20", previous, "Срок оплаты"),
    ]:
        row = ledger.Record(rev=0, kind=kind, day=day, title=label, account="Кошелёк",
                            category="Услуги" if kind == "expense" else "", currency="USD", amount=amount)
        await st.edit(ledger.STORE, str(uuid4()), 0, {**row.clean(), "source": "Вручную"})
    async with get_session() as db:
        for n in range(2):
            db.add(EventRow(source="gmail", account="fixture", source_event_id=str(n), project="personal",
                            occurred_at=utc_naive_now(), triage_status="done",
                            content_text="Receipt charged 12 USD transaction ID C5000000",
                            metadata_={"from": "Shop <pay@shop.example>"}))
    page, errors = await browser.open_console(chromium, served, width, "#summary")
    try:
        await page.route("**/api/studio/team", lambda route: route.continue_())
        await page.evaluate("location.hash='department'")
        await page.locator('[data-profile="office-budget"]').click()
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        await view.get_by_text("На проверку · 1", exact=True).wait_for()
        assert "70 USD" in await view.locator(".fin-metric.total").inner_text()
        assert "30 USD" in await view.locator(".fin-metric.minus").inner_text()
        assert await view.locator(".fin-month-col").count() == 6
        assert await view.locator(".fin-late").count() == 1
        await browser.shot(page, f"budget-{width}")
        await view.get_by_text("На проверку · 1", exact=True).click()
        await view.get_by_text("Объединено подтверждений · 2").wait_for()
        await view.get_by_role("button", name="Проверить", exact=True).click()
        await view.get_by_text("Сверить источники · 2").click()
        await view.get_by_text("Receipt charged", exact=False).first.wait_for()
        await view.get_by_label("Плательщик", exact=True).select_option("self")
        await view.get_by_label("Владелец счёта", exact=True).select_option("self")
        await view.get_by_label("Название", exact=True).fill("Разовая покупка")
        await view.get_by_text("Подтвердить запись", exact=True).click()
        await view.get_by_text("Разовая покупка", exact=True).wait_for()
        await view.get_by_label("Тип операции").select_option("income")
        assert await view.locator(".fin-entry").count() == 1
        await view.get_by_label("Тип операции").select_option("expense")
        await view.get_by_label("Фильтр категорий").select_option("Услуги")
        assert await view.locator(".fin-entry").count() == 1
        await view.get_by_label("Фильтр категорий").select_option("")
        await view.get_by_text("Разовая покупка", exact=True).click()
        await view.get_by_text("Отменить последнее изменение").click()
        await view.get_by_text("Объединено подтверждений · 2").wait_for()
        await view.get_by_role("button", name="Баланс и история", exact=True).click()
        await view.get_by_role("button", name="Календарь", exact=True).click()
        await view.get_by_text("Создать ежемесячный план").click()
        assert await view.get_by_label("Повтор", exact=True).input_value() == "monthly"
        await view.get_by_text("Сохранить", exact=True).click()
        await view.get_by_text("повторяется каждый месяц", exact=False).first.wait_for()
        assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_finance_history_shows_bank_archive_without_mail(served, chromium, monkeypatch, width):
    await empty_feed()
    monkeypatch.delenv("VERA_FINANCE_SOURCES", raising=False)
    today = ledger.today().isoformat()
    at = int(utc_naive_now().replace(tzinfo=st.TZ).timestamp())
    for owner, key, account in (("self", "fixture-self", "Мой тестовый счёт"),
                                ("mother", "fixture-mother", "Тестовый счёт мамы")):
        await st.put(mono_sync.STORE, owner, {"since": at, "accounts": {key: {"account": account,
            "currency": "UAH", "active": True, "credit": 0, "net": "10.00", "cursor": at - 1, "recent": at}}})
        await st.put(mono_sync.CACHE, key + ":" + today[:7], {"items": {"fixture": {"day": today, "at": at,
            "amount": "-2.50", "balance": "10.00", "hold": owner == "mother", "transfer": False}}})
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        await view.get_by_role("button", name="Ручной журнал и исключения").click()
        await view.get_by_role("button", name="Разобрать историю", exact=True).click()
        await view.get_by_text("Выписки mono · 2", exact=True).wait_for()
        await view.get_by_text("Мой тестовый счёт", exact=False).wait_for()
        await view.get_by_text("Тестовый счёт мамы · Удержание", exact=False).wait_for()
        assert await view.get_by_role("checkbox").count() == 0
        assert not await st.rows(ledger.STORE)
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_finance_history_preview_drilldown_and_undo(served, chromium, monkeypatch, width):
    async def fake(**kwargs):
        return {"total": {"cost_usd": 0}}

    monkeypatch.setattr(studio_broker, "usage", fake)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    async with get_session() as db:
        for n in range(3):
            db.add(EventRow(source="gmail", account="fixture", source_event_id=str(n), project="personal",
                            occurred_at=utc_naive_now(), triage_status="done",
                            metadata_={"merchant_id": "one" if n < 2 else "two", "merchant_name": "Магазин",
                                       "payer": "self", "account_owner": "self"},
                            content_text=f"Receipt charged {10+n} USD transaction ID D50{n}"))
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    page.set_default_timeout(12000)
    view = browser.window(page, "finance").locator(".fin-page")
    await view.get_by_role("button", name="Ручной журнал и исключения").click()
    try:
        await view.get_by_text("На проверку · 3", exact=True).wait_for()
        await view.get_by_text("Разобрать историю", exact=True).click()
        await view.get_by_text("Неразобрано · 3", exact=True).wait_for()
        assert await view.locator(".fin-group").count() == 2
        group = view.locator(".fin-group").filter(has_text="2 оп.")
        await group.get_by_label("Выбрать группу").check()
        await view.get_by_label("Основная категория").fill("Дом")
        await view.get_by_label("Запомнить для будущих").check()
        await view.get_by_text("Предварительный просмотр").click()
        await view.get_by_text("Сначала проверьте факт", exact=False).wait_for()
        await view.get_by_label("Подтверждаю факт").check()
        await view.get_by_text("Предварительный просмотр").click()
        await view.get_by_text("добавится · 2", exact=False).wait_for()
        assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        await browser.shot(page, f"history-{width}")
        await view.get_by_text("Применить к выбранным").click()
        await view.get_by_text("Неразобрано · 1", exact=True).wait_for()
        await view.get_by_role("button", name="Назад", exact=True).click()
        await view.get_by_role("button", name="дом", exact=True).click()
        assert await view.locator(".fin-entry").count() == 2
        await view.get_by_text("Обзор", exact=True).click()
        await view.locator(".fin-month-col").last.click()
        assert await view.locator(".fin-entry").count() == 2
        await view.get_by_text("Обзор", exact=True).click()
        await view.get_by_text("Разобрать историю", exact=True).click()
        await view.get_by_text("Отменить изменение группы").click()
        await view.get_by_text("Неразобрано · 3", exact=True).wait_for()
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_finance_review_distinguishes_gaps_repeats_and_empty_ledger(served, chromium, monkeypatch, width):
    async def fake(**kwargs):
        return {"total": {"cost_usd": 0}}

    monkeypatch.setattr(studio_broker, "usage", fake)
    monkeypatch.setenv("VERA_FINANCE_SOURCES", '[["gmail","fixture"]]')
    async with get_session() as db:
        for n, (text, state) in enumerate([
            ("Receipt charged 11 USD transaction ID TEST0001", "done"),
            ("Receipt charged 11 USD transaction ID TEST0001", "done"),
            ("Receipt charged 11 USD transaction ID TEST0002", "done"),
            ("Payment due", "pending"), ("Receipt", "done"),
        ]):
            db.add(EventRow(source="gmail", account="fixture", source_event_id=str(n), project="personal",
                            occurred_at=utc_naive_now(), triage_status=state, content_text=text,
                            metadata_={"from": "Shop <pay@shop.example>"}))
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    view = browser.window(page, "finance").locator(".fin-page")
    await view.get_by_role("button", name="Ручной журнал и исключения").click()
    try:
        await view.get_by_text("На проверку · 2", exact=True).wait_for()
        await view.get_by_role("button", name="Журнал", exact=True).click()
        assert await view.locator(".fin-entry").count() == 0
        await view.get_by_text("Предложения ждут проверки · 2", exact=True).click()
        await view.get_by_text("Из них возможных повторов · 1", exact=False).wait_for()
        assert await view.locator(".fin-draft").count() == 2
        await view.get_by_text("Объединено подтверждений · 2", exact=True).wait_for()
        await view.get_by_text("Источники · 1 · возможных пропусков 2", exact=True).click()
        await view.get_by_text("Сумма не распознана · 1", exact=True).wait_for()
        await view.get_by_text("Обработка не завершена · 1", exact=True).wait_for()
        assert await view.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
