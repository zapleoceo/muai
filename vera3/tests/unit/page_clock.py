"""Часы страницы для браузерных тестов с закреплённым днём.

Данные такого теста лежат в закреплённом дне, а месяц и «сегодня» экран берёт из часов браузера. Если не закрепить и их,
тест падает, как только наступит другой месяц. День сервера тест закрепляет сам (`ledger.today`)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

ICT = timezone(timedelta(hours=7))


def on_day(browser, day: date):
    """Каждая страница браузера открывается в полдень этого дня по Вьетнаму. Часы идут, таймеры срабатывают."""
    plain = browser.new_context

    async def pinned(**options):
        context = await plain(**options)
        await context.clock.install(time=datetime.combine(day, time(12), ICT))
        return context

    browser.new_context = pinned
    return browser
