"""Plan and fact in the card: read on demand, no sideways scroll of the page."""

# ruff: noqa: F811
import pytest
from test_card_sessions import session
from test_console_browser import (  # noqa: F401
    chromium,
    no_sideways_scroll,
    open_console,
    served,
    shot,
)
from test_office_accounting import event, seed
from vera_shared.db.engine import get_session


@pytest.mark.asyncio
@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
@pytest.mark.parametrize("width", [375, 1280])
async def test_plan_and_fact(chromium, served, monkeypatch, width):
    await seed(monkeypatch)
    page, problems = await open_console(chromium, served, width, "#task:main:T-full")
    asked: list[str] = []
    page.on("request", lambda r: asked.append(r.url) if "office/accounting" in r.url else None)
    try:
        block = page.locator("[data-key='accounting']")
        await page.locator("[data-key='details'] > summary").click()
        await page.locator("[data-key='service'] > summary").click()
        await block.wait_for()
        assert asked == []
        await block.locator("summary").click()
        await block.get_by_text("меньше на 24\u00a0мин", exact=True).wait_for()
        await block.get_by_text("Распознавание и диспетчер", exact=True).first.wait_for()
        assert await block.locator("dt", has_text="Из них").all_inner_texts() == [
            "Из них отмечена работа", "Из них ожидание", "Из них не отмечено"]
        assert len(asked) == 1 and await no_sideways_scroll(page)
        await shot(page, f"accounting-card-{width}")
        assert not problems
    finally:
        await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("served", ["unseeded"], indirect=True)
@pytest.mark.parametrize("width", [375, 1280])
async def test_a_silent_tail_is_shown_next_to_the_holding(chromium, served, monkeypatch, width):
    await seed(monkeypatch)
    async with get_session() as db:
        db.add_all(session("T-app", 1, 90, 89.55, instance=""))
        db.add_all([event("T-app", 89.9, "paused", "dot"), event("T-app", 89.8, "resumed", "dot")])
    page, problems = await open_console(chromium, served, width, "#task:main:T-app")
    try:
        block = page.locator("[data-key='accounting']")
        await page.locator("[data-key='details'] > summary").click()
        await page.locator("[data-key='service'] > summary").click()
        await block.locator("summary").click()
        await block.get_by_text("Дот: отмечено не всё время", exact=False).wait_for()
        shown = dict(zip(await block.locator("dt").all_inner_texts(), await block.locator("dd").all_inner_texts(),
                         strict=True))
        assert {name: text.replace("\u00a0", " ") for name, text in shown.items()}.items() >= {
            "Подтверждённая работа": "не меньше 27 с", "Была у исполнителя": "1 ч", "Из них отмечена работа": "27 с",
            "Пауза во время прогона": "6 с, это время входит в работу",
            "Из них не отмечено": "59 мин", "Работа против плана": "не сравнить"}.items()
        assert await no_sideways_scroll(page)
        await shot(page, f"accounting-tail-{width}")
        assert not problems
    finally:
        await page.context.close()
