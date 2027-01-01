"""Cards given together, in Chromium: the board and the open card tell the real stage."""
from __future__ import annotations

import re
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
from view_hold import hold_in_view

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

        for key, column, stage in (
                ("st-2", "waiting", "ждёт карточку st-1"),
                ("st-3", "waiting", "вместе с другими, отчётов ещё нет"),
                ("st-4", "new", "отчётов о работе не было")):
            await expect(card(key, column).locator(".klast")).to_contain_text(stage)
        await expect(card("st-1", "work").locator(".klast .kfoot")).to_contain_text(":")  # the time of the report
        for key in ("st-2", "st-3"):
            await expect(card(key, "waiting")).not_to_contain_text("в работе")
            await expect(card(key, "waiting")).not_to_contain_text("Контроль не назначен")
            assert "в работе" not in await card(key, "waiting").get_attribute("title")
        await expect(card("st-4", "new").locator(".klast")).to_contain_text("Требуется подбор исполнителя PM")
        await expect(card("st-4", "new").locator(".kwho")).to_contain_text("Без исполнителя")
        await expect(board.locator("[data-task=T-held] .klink")).to_have_count(0)
        for key, column in (("st-1", "work"), ("st-2", "waiting"), ("st-3", "waiting")):  # одна пачка
            await expect(card(key, column).locator(".klink")).to_have_text("А · 3")
        await expect(card("st-4", "new").locator(".klink")).to_have_count(0)  # возвращённая из пачки вышла
        column = board.locator("[data-column=waiting]")
        await expect(column.locator(".kcol-title")).to_have_text("Ждут")
        await expect(column.locator(".count")).to_have_text("3")
        await card("st-2", "waiting").scroll_into_view_if_needed()
        for line in await board.locator(".klast > p:not(.kfoot)").all():
            assert await line.evaluate("node => node.scrollWidth <= node.clientWidth")
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"{width}-batch-board")

        # the journal has an event about st-1 only, the card behind it changes too, without its number
        await mark_card(room="main", task_id="st-1", personal=True, agent="owner")
        await expect(card("st-2", "waiting").locator(".klast")).to_contain_text("ждёт другую карточку")
        await expect(card("st-2", "waiting")).not_to_contain_text("st-1")

        await card("st-3", "waiting").click()
        state = page.locator('[data-card="task:main:st-3"] .task-state')
        await expect(state.locator(".status")).to_have_text("Выдана, не начата")
        await expect(state).to_contain_text("отчётов ещё нет")
        assert "tone-wait" in await state.get_attribute("class")
        people = page.locator('[data-card="task:main:st-3"] .task-people')
        await expect(people.locator("dt").first).to_have_text("Назначен")
        await expect(people).not_to_contain_text("В работе")
        await browser.shot(page, f"{width}-batch-card")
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
          const {workers} = await import('./static/js/views/agent-directory.js');
          const {assignments} = await import('./static/js/views/executors.js');
          const person = {agent:'dot', session:'One', tasks:[], assigned:[], reserved:[{room:'main', task_id:'x', title:'X'}]};
          const item = (stage, extra = {}, more = {}) => ({state:'in_progress', holder:{agent:'dot'},
            batch:{stage, since:null, reported:false, after:[], after_hidden:false, overdue:false, ...extra}, ...more});
          const claimed = data => cardPath({events:[{id:1, at:'2026-12-24T10:00:00', kind:'claimed', agent:'dot', data}]}, null)
            .steps[0].word;
          return {
            text: [item('waiting', {after:['a', 'b']}), item('waiting', {after:['a'], after_hidden:true}),
              item('waiting', {after_hidden:true}), item('next'), item('returned', {reported:true}), item('parked'),
              item('blocked'), item('active', {reported:true}), item('active', {after:['a']})].map(batchText),
            plain: [batchText({state:'in_progress'}), batchStatus({state:'in_progress'}), statusOf({state:'in_progress'}).word],
            asks: statusOf(item('given', {}, {asks_owner:true})).word,
            paused: statusOf(item('given', {}, {state:'paused'})).word,
            silent: [['next', {overdue:true}], ['next'], ['given'], ['active']]
              .map(([s, more]) => statusOf(item(s, more, {state:'stale_progress'})).group),
            late: flowStage(item('next', {overdue:true}, {state:'stale_progress'})),
            person: [workers({people:[person]})[0].stateName, assignments(person)[0][1]],
            flow: ['next', 'given', 'waiting', 'active'].map(s => flowStage(item(s))),
            view: ['given', 'active'].map(s => cardView(item(s)).stage),
            path: [claimed(null), claimed({batch:'batch-1'})],
          };
        }""")
        assert found["text"] == [
            "Выдана, ждёт карточки a, b", "Выдана, ждёт карточку a и ещё одну", "Выдана, ждёт другую карточку",
            "Первая на очереди у исполнителя, отчётов ещё нет", "Вернули в очередь", "Отложена исполнителем", "Остановлена",
            "Начата", "Начата, отчётов ещё нет, но сначала нужно закончить карточку a"]
        assert found["plain"] == [None, None, "в работе"]
        assert found["asks"] == "? Нужен ваш ответ" and found["paused"] == "На паузе"
        assert found["silent"] == ["stuck", "waiting", "waiting", "stuck"] and found["late"] == "problems"
        assert found["flow"] == ["wait", "wait", "wait", None] and found["view"] == ["waiting", "work"]
        assert found["person"] == ["Не на связи", "Выдана, не начата"]
        assert found["path"] == ["Взята", "Выдана"]
        assert errors == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_every_screen_counts_the_same(served, chromium, sqlite_db, on, width) -> None:  # noqa: F811
    """st-1 has a report, st-2 and st-3 are not started. T-held of the common seed is alone and waits for the owner."""
    await _seed(sqlite_db)
    page, errors = await browser.open_console(chromium, served, width)
    try:
        gantt = page.get_by_role("region", name="Диаграмма Ганта")
        await hold_in_view(gantt)
        for key, bars, phrase in (("st-1", 2, "получил задачу, но не начал"), ("st-2", 1, "получил задачу, ещё не начал"),
                                  ("st-3", 1, "получил задачу, ещё не начал")):
            lane = gantt.locator(".gantt-lane", has_text=TITLES[key])
            await expect(lane.locator(".gantt-bar[data-kind=held]")).to_have_count(bars)
            await expect(lane.get_by_role("img")).to_have_attribute("aria-label", re.compile(phrase))
        found = await page.evaluate("""async () => {
          const {api} = await import('./static/js/kit.js');
          const {cardLoad, cardView} = await import('./static/js/shell/virtual-office-model.js');
          const {groupTasks} = await import('./static/js/store.js');
          const [board, overview, telemetry] = await Promise.all(['queue/board', 'overview', 'office/telemetry'].map(p => api(p)));
          const mine = board.items.filter(i => i.task_id.startsWith('st-'));
          const groups = groupTasks(mine), office = cardLoad(mine.filter(i => i.holder).map(cardView));
          const total = key => overview.executors.reduce((n, e) => n + (e[key] ?? []).filter(t => t.task_id.startsWith('st-')).length, 0);
          return {
            board: [groups.work.length, groups.waiting.length], map: [office.work, office.waiting],
            header: [total('tasks'), total('reserved')],
            telemetry: [telemetry.current.tasks.states.working, telemetry.current.tasks.states.reserved],
          };
        }""")
        assert found == dict.fromkeys(("board", "map", "header", "telemetry"), [1, 2])
        await gantt.scroll_into_view_if_needed()
        await browser.shot(page, f"{width}-batch-desk")
        assert await browser.no_sideways_scroll(page)
        assert errors == []
    finally:
        await page.context.close()
