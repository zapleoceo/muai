"""Причина блокировки и роли на рабочей строке до открытия подробностей."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_inbox_browser import ITEM, TASK, payload

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
INCIDENT = "2026-12-20T09:11:00Z"
CHECK = "2026-12-20T09:40:00Z"


def _problem(kind, ident=None, *, signal=None, actor=None, executor=None, unaccepted=False):
    problem = {"kind": kind, "actor": actor, "executor": executor, "at": INCIDENT if actor else None,
               "reason": "Нет доступа к <архиву>", "next": "Запросить выгрузку", "event_id": 72 if actor else None,
               "unaccepted": unaccepted}
    task = {**TASK, "state": kind, "problem": problem, "responsible": "Текущий", "group": "stuck",
            "owner_signal": signal, "holder": "Дежурный", "next": "Прежний шаг", "checkpoint": CHECK}
    return {**ITEM, "id": ident or kind, "source": "office", "task": task}


@pytest.mark.parametrize("width", [375, 1280])
async def test_problem_cause_and_roles_are_distinct_in_summary_and_details(served, chromium, width):
    data = payload(None, False)
    data.update(next=None, owners={}, items=[
        _problem("blocked", actor="Проверяющий", executor="Первый"),
        _problem("blocked", "missing"),
        _problem("lease_expired", executor="Получатель", unaccepted=True),
        _problem("stale_progress", executor="Сборщик"),
        _problem("recovery_hold", actor="Оператор", executor="Исполнитель"),
        _problem("blocked", "ask", signal="question"),
        _problem("blocked", "later", signal="deferred"),
    ])
    page, errors = await browser.open_console(chromium, served, width)
    try:
        await page.route(re.compile(r"/console/api/inbox(\?|$)"), lambda route: route.fulfill(json=data))
        await page.evaluate("location.hash='inbox'")
        view = browser.view(page, "inbox")
        await view.get_by_role("button", name="Лента", exact=True).click()
        await expect(view.locator('[data-id="ask"] .inbox-stage')).to_have_text("? Нужен ваш ответ")
        await expect(view.locator('[data-id="later"] .inbox-stage')).to_have_text("◷ Отложено вами")
        await expect(view.locator(".inbox-item:visible")).to_have_count(7)
        first = view.locator('[data-id="blocked"]')
        summary = first.locator("summary")
        for phrase in ("Заблокировано", "Автор блокировки · Проверяющий", "Не завершил разбор · Первый",
                       "Исполнитель · Дежурный", "Нет доступа к <архиву>", "Следующий шаг · Запросить выгрузку"):
            await expect(summary).to_contain_text(phrase)
        assert await summary.locator("time").evaluate_all("ts=>ts.map(t=>t.dateTime)") == [INCIDENT, CHECK]
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        missing = view.locator('[data-id="missing"] summary')
        await expect(missing).to_contain_text("Автор блокировки · Не указан")
        await expect(missing).to_contain_text("Не завершил разбор · Не указан")
        await expect(missing).to_contain_text("Время проблемы неизвестно")
        await expect(view.locator('[data-id="lease_expired"] summary')).to_contain_text("Не принял задачу · Получатель")
        await expect(view.locator('[data-id="stale_progress"] summary')).to_contain_text("Нет обновления")
        await expect(view.locator('[data-id="recovery_hold"] summary')).to_contain_text("Автор отметки · Оператор")
        await summary.click()
        facts = first.locator(".inbox-path")
        for phrase in ("Проверяющий", "Первый", "Дежурный", "Нет доступа к <архиву>", "Запросить выгрузку", "№72"):
            await expect(facts).to_contain_text(phrase)
        # Incident roles stay separate; the only current executor is the actual lease holder.
        executor = facts.locator(".inbox-step").filter(has=page.get_by_text("Исполнитель", exact=True))
        await expect(executor).to_have_count(1)
        await expect(executor.locator("dd")).to_be_visible()
        await expect(executor.locator("dd")).to_have_text("Дежурный")
        await expect(facts.get_by_text("Отвечает", exact=True)).to_have_count(0)
        await expect(facts.get_by_text("Текущий", exact=True)).to_have_count(0)
        assert "Кто поможет" not in await facts.inner_text()
        assert "Прежний шаг" not in await facts.inner_text()
        assert not errors
    finally:
        await page.context.close()
