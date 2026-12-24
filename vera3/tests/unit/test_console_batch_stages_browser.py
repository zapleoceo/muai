"""Cards given together, in Chromium: the board, the section of executors and the open card tell the real stage."""
from __future__ import annotations

from datetime import timedelta

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from sqlalchemy import update
from test_office_batch_stages import (  # noqa: F401
    _add,
    _ask,
    _give_back,
    _join,
    _progress,
    coder,
    on,
)
from test_office_self_pickup import _card
from vera_shared.db.models_room import RoomTaskEventRow
from vera_shared.room.privacy import mark_card
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
served = browser.served
chromium = browser.chromium
PR = [{"kind": "url", "ref": "https://github.com/o/r/pull/1"}]
TITLES = {"st-1": "Исправить отчёт", "st-2": "Проверить отчёт", "st-3": "Описать отчёт", "st-4": "Перевести отчёт"}


async def _seed(db) -> None:
    """st-1 has a report, st-2 waits for its file, st-3 has not been started, st-4 is given back.

    Everything was given three hours ago, so without its stage a silent card reads as stuck."""
    files = {"st-1": "one.py", "st-2": "one.py", "st-3": "three.py", "st-4": "four.py"}
    await _add(db, *(_card(key, title=title, refs=PR, paths=[files[key]], priority=1) for key, title in TITLES.items()))
    one = await _join("One")
    assert len((await _ask(one))["batch"]["cards"]) == 4
    async with db() as s:
        await s.execute(update(RoomTaskEventRow).where(
            RoomTaskEventRow.kind == "claimed", RoomTaskEventRow.task_id.in_(TITLES)).values(
                at=utc_naive_now() - timedelta(hours=3)))
    await _progress(db, one, "st-1")
    await _give_back(db, one, "st-4")


@pytest.mark.parametrize("width", [375, 1280])
async def test_every_stage_is_named(served, chromium, sqlite_db, on, width) -> None:  # noqa: F811
    await _seed(sqlite_db)
    page, errors = await browser.open_console(chromium, served, width, "#tasks")
    try:
        board = browser.view(page, "tasks").locator(".board")

        def card(key: str, column: str):
            return board.locator(f"[data-column={column}] [data-task={key}]")

        for key, column, status, stage in (
                ("st-1", "work", "в работе", "Начата, первый отчёт"),
                ("st-2", "work", "ждёт очереди", "ждёт карточку st-1"),
                ("st-3", "work", "выдана, не начата", "вместе с другими, отчётов ещё нет"),
                ("st-4", "new", "вернули в очередь", "отчётов о работе не было")):
            await expect(card(key, column).locator(".status")).to_contain_text(status)
            await expect(card(key, column).locator("[data-batch]")).to_contain_text(stage)
            await expect(card(key, column).locator("[data-batch]")).to_contain_text(":")  # the time
        for key in ("st-2", "st-3"):
            await expect(card(key, "work")).not_to_contain_text("в работе")
            await expect(card(key, "work")).not_to_contain_text("Контроль не назначен")
            assert "в работе" not in await card(key, "work").get_attribute("title")
        await expect(card("st-4", "new")).not_to_contain_text("Держит")
        await expect(board.locator("[data-task=T-held] [data-batch]")).to_have_count(0)
        await card("st-2", "work").scroll_into_view_if_needed()
        for line in await board.locator("[data-batch]").all():
            assert await line.evaluate("node => node.scrollWidth <= node.clientWidth")
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"{width}-batch-board")

        # the journal has an event about st-1 only, the card behind it changes too, without its number
        await mark_card(room="main", task_id="st-1", personal=True, agent="owner")
        await expect(card("st-2", "work").locator("[data-batch]")).to_contain_text("ждёт другую карточку")
        await expect(card("st-2", "work")).not_to_contain_text("st-1")

        await card("st-3", "work").click()
        facts = page.locator('[data-card="task:main:st-3"] dl.facts').first
        await expect(facts).to_contain_text("отчётов ещё нет")
        await browser.shot(page, f"{width}-batch-card")
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_only_a_started_card_is_shown_as_work(served, chromium, sqlite_db, on, width) -> None:  # noqa: F811
    await _seed(sqlite_db)
    page, errors = await browser.open_console(chromium, served, width, "#agents-now")
    try:
        root = browser.view(page, "agents-now")

        def row(lane: str, title: str):
            return root.locator(f".an-section[data-lane={lane}] .an-row",
                                has=page.get_by_role("button", name=f"«{title}»", exact=True))

        await expect(row("work", TITLES["st-1"])).to_contain_text("в работе")
        await expect(row("work", TITLES["st-1"]).locator(".an-more")).to_have_count(0)
        await expect(row("wait", TITLES["st-2"])).to_contain_text(f"ждёт → карточку «{TITLES['st-1']}»")
        await expect(row("wait", TITLES["st-3"])).to_contain_text("ждёт → свою очередь")
        await expect(row("wait", TITLES["st-3"])).to_contain_text("выдана, не начата · 3")
        await expect(root.locator(".an-section[data-lane=stuck]")).to_have_count(0)
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"{width}-batch-now")
        assert errors == []
    finally:
        await page.context.close()


async def test_words_of_a_stage(served, chromium) -> None:
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async () => {
          const {batchStatus, batchText} = await import('./static/js/batch-stage.js');
          const {statusOf} = await import('./static/js/ui.js');
          const {flowStage, cardView} = await import('./static/js/shell/virtual-office-model.js');
          const {cardPath} = await import('./static/js/shell/virtual-office-path.js');
          const item = (stage, extra = {}, more = {}) => ({state:'in_progress', holder:{agent:'dot'},
            batch:{stage, since:null, reported:false, after:[], after_hidden:false, ...extra}, ...more});
          const claimed = data => cardPath({events:[{id:1, at:'2026-12-24T10:00:00', kind:'claimed', agent:'dot', data}]}, null)
            .steps[0].word;
          return {
            text: [item('waiting', {after:['a', 'b']}), item('waiting', {after:['a'], after_hidden:true}),
              item('waiting', {after_hidden:true}), item('next'), item('returned', {reported:true}), item('parked'),
              item('blocked')].map(batchText),
            plain: [batchText({state:'in_progress'}), batchStatus({state:'in_progress'}), statusOf({state:'in_progress'}).word],
            asks: statusOf(item('given', {}, {asks_owner:true})).word,
            paused: statusOf(item('given', {}, {state:'paused'})).word,
            silent: ['next', 'given', 'active'].map(s => statusOf(item(s, {}, {state:'stale_progress'})).group),
            flow: ['next', 'given', 'waiting', 'active'].map(s => flowStage(item(s))),
            view: ['given', 'active'].map(s => cardView(item(s)).stage),
            path: [claimed(null), claimed({batch:'batch-1'})],
          };
        }""")
        assert found["text"] == [
            "Выдана, ждёт карточки a, b", "Выдана, ждёт карточку a и ещё одну", "Выдана, ждёт другую карточку",
            "Первая на очереди у исполнителя, отчётов ещё нет", "Вернули в очередь", "Отложена исполнителем", "Остановлена"]
        assert found["plain"] == [None, None, "в работе"]
        assert found["asks"] == "? Нужен ваш ответ" and found["paused"] == "На паузе"
        assert found["silent"] == ["stuck", "work", "stuck"]
        assert found["flow"] == ["work", "wait", "wait", "work"] and found["view"] == ["waiting", "work"]
        assert found["path"] == ["Взята", "Выдана"]
        assert errors == []
    finally:
        await page.context.close()
