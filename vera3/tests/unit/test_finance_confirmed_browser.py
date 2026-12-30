"""Подтверждённое владельцем не спрашивают второй раз, даже если назначение неполное. Данные выдуманы."""
from __future__ import annotations

import pytest
import test_console_browser as browser
from dashboard.console.finance import bybit, bybit_sync, ledger
from dashboard.console.studio_team import state as st
from financier_support import ddl, sql
from test_finance_bybit_sync import ACCOUNTS, EDITS, FEED
from vera_shared.db.engine import get_session

chromium, served = browser.chromium, browser.served
SCOPE = "a" * 64


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_confirmed_operations_leave_the_review(served, chromium, monkeypatch, width):
    monkeypatch.setattr(bybit, "account_scope", lambda: SCOPE)
    day = ledger.today().isoformat()
    ids = {letter: f"bybit-{day[:4]}{day[5:7]}{letter * 26}" for letter in "cd"}
    await st.put(bybit_sync.STORE, f"{SCOPE}/{day[:7]}", {"at": st.clock(), "items": {
        key: {"id": key, "source": "Bybit Card", "day": day, "currency": "USD", "amount": amount, "kind": "expense",
              "title": f"Покупка {amount}", "payer": "unknown", "account_owner": "unknown", "classification": "receipt",
              "merchant": {"name": "", "category": "", "id": "", "scope": "", "mixed": False}, "proof": letter * 64,
              "reason": "Сверьте", "preview": "Bybit", "evidence": [key], "monthly_hint": False}
        for (letter, key), amount in zip(ids.items(), ("11", "12"), strict=True)}})
    await ddl(get_session, (ACCOUNTS, FEED, EDITS))
    await sql(get_session, "INSERT INTO fin_accounts VALUES (1, 'Bybit', :r)", {"r": "bybit:" + SCOPE})
    await sql(get_session, "INSERT INTO fin_transactions (id, account_id, external_hash, status, explained_by, explanation)"
              " VALUES (1, 1, :h, 'explained', 'owner', 'Обед')", {"h": bybit_sync.HASH + "c" * 64})
    record = ledger.Record(rev=0, kind="expense", title="Запись без счёта", amount="9", currency="USD", day=day)
    await st.edit(ledger.STORE, "plain", 0, {**record.clean(), "source": "Fixture"})
    page, errors = await browser.open_console(chromium, served, width, "#finance")
    try:
        view = browser.window(page, "finance").locator(".fin-page")
        history = view.get_by_role("region", name="История транзакций")
        lunch = history.locator(".fin-entry").filter(has_text="Покупка 11")
        await lunch.wait_for()
        assert "Обед" not in await lunch.inner_text() and await lunch.get_attribute("data-attention") is None
        await lunch.locator("summary").first.click()
        assert (await lunch.inner_text()).count("Обед") == 1  # объяснение напечатано один раз
        assert "Подтверждено вами" in await lunch.inner_text()
        plain = history.locator(".fin-entry").filter(has_text="Запись без счёта")
        assert "Назначение неполное" not in await plain.inner_text()
        await plain.locator("summary").first.click()
        assert "Назначение неполное: счёт" in await plain.inner_text()
        await browser.shot(page, f"synthetic-finance-confirmed-{width}")
        await view.get_by_role("button", name="На разбор", exact=True).click()
        await history.get_by_text("Покупка 12", exact=True).wait_for()
        assert await history.locator(".fin-entry").count() == 1
        assert await browser.no_sideways_scroll(page)
        assert not errors
    finally:
        await page.context.close()
