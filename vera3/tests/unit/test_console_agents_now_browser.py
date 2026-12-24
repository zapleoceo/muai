"""Раздел «Сейчас» в Chromium: порядок секций, склейка источников, сбои и обновление на месте."""
from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.db.models_office_registry import (
    OfficeExecutorEventRow,
    OfficeExecutorReportRow,
    OfficeExecutorRow,
)
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
served = browser.served
chromium = browser.chromium
LONG = "Проверить выгрузку отчётов и сверить итоги за прошлую неделю с исходными данными"


async def _seed(sqlite_db) -> None:
    """К T-held (вопрос владельцу) и T-free из общей фикстуры: двое работают, у третьего старый отчёт,
    одна передача не принята, один исполнитель пропал, один свободен."""
    now = utc_naive_now()

    def ago(minutes: int):
        return now - timedelta(minutes=minutes)

    issued = {}
    for principal, label in (("codex", "alpha"), ("codex", "beta"), ("dot", "gamma"), ("dot", "delta")):
        issued[label] = await register_instance(principal=principal, label=label, session=f"now-{label}")
    stale = issued["gamma"]
    async with sqlite_db() as db:
        db.add(OfficeExecutorRow(executor_id=stale["instance_id"], principal="dot", runtime="codex-cli",
                                 machine="vps", status="busy", epoch=stale["epoch"], last_seen_at=now))
        await db.flush()
        db.add(OfficeExecutorEventRow(executor_id=stale["instance_id"], at=ago(120), kind="hello",
                                      data={"epoch": stale["epoch"]}))
        db.add(OfficeExecutorReportRow(executor_id=stale["instance_id"], at=ago(90), body={}))
        for key, title, agent, session, step, extra in (
            ("N-a", LONG, "codex", "now-alpha", 4, {}),
            ("N-b", "Собрать макет", "codex", "now-beta", 19, {}),
            ("N-c", "Проверить копии", "dot", "now-gamma", 5, {}),
            ("N-hand", "Передать настройку", "claude", "s-2", 14, {"pending_handoff_to": "dot"}),
            ("N-lost", "Обновить журнал", "codex", "gone", 140, {"lease_until": ago(130)}),
        ):
            db.add(RoomTaskRow(**{
                "room": "main", "task_id": key, "title": title, "created_by": "codex", "status": "in_progress",
                "lease_holder": agent, "holder_session": session, "lease_until": now + timedelta(hours=1),
                "last_progress_at": ago(step), "updated_at": utc_naive_now(), **extra}))
            db.add(RoomTaskEventRow(room="main", task_id=key, kind="claimed", agent=agent, session=session,
                                    at=ago(step + 18)))
        db.add(RoomTaskEventRow(room="main", task_id="N-hand", kind="handoff_offer", agent="claude",
                                session="s-2", at=ago(12), data={"action": "offer", "to": "dot"}))


def _row(root, title: str):
    return root.locator(".an-row", has=root.page.get_by_role("button", name=f"«{title}»"))


async def _fits(page, root) -> bool:
    return (await browser.no_sideways_scroll(page)
            and await root.evaluate("node => node.scrollWidth <= node.clientWidth"))


@pytest.mark.parametrize("dark", [False, True])
@pytest.mark.parametrize("width", [375, 1280])
async def test_who_works_waits_and_is_stuck(served, chromium, sqlite_db, width, dark):
    await _seed(sqlite_db)
    page, errors = await browser.open_console(chromium, served, width, "#agents-now")
    try:
        await page.evaluate("dark => document.body.classList.toggle('dark', dark)", dark)
        root = browser.view(page, "agents-now")
        await expect(root.locator(".an-section h2")).to_have_text(["Застряло · 1", "Ждут · 2", "Работают · 3"])
        await expect(root.locator("button.an-count")).to_have_text(
            ["3 Работают", "2 Ждут", "1 Застряло", "1 Без исполнителя"])
        await expect(root.locator(".an-dispatcher")).to_contain_text("Диспетчер:")

        lost = root.locator(".an-section[data-lane=stuck] .an-row")
        await expect(lost).to_contain_text("Обновить журнал")
        await expect(lost).to_contain_text(re.compile(r"исполнитель пропал · 2\s+ч\s+1\d\s+мин"))
        await expect(lost).to_contain_text("контроль не назначен")

        waiting = root.locator(".an-section[data-lane=wait] .an-row")
        await expect(waiting.nth(0)).to_contain_text("ждёт → владельца")
        await expect(waiting.nth(0)).to_contain_text("вопрос")
        await expect(waiting.nth(1)).to_contain_text("ждёт → Дот")
        await expect(waiting.nth(1)).to_contain_text(re.compile(r"передача не принята · 1[2-4]\s+мин"))

        work = _row(root, LONG)
        await expect(work.locator(".an-who")).to_contain_text("Codex")
        await expect(work.locator(".an-why")).to_contain_text(re.compile(r"в работе · с .*\d\d:\d\d · 2[2-4]\s+мин"))
        await expect(work.locator(".an-extra")).not_to_contain_text("⚠")
        await expect(_row(root, "Собрать макет").locator(".an-extra")).to_contain_text("⚠")
        old = _row(root, "Проверить копии")
        await expect(old).to_have_attribute("data-stale", "1")
        await expect(old).to_contain_text("отчёт устарел")
        await expect(old).to_contain_text("по последнему отчёту")

        # Счётчик оставляет одну секцию, повторное нажатие возвращает все.
        await root.locator("button.an-count[data-lane=wait]").click()
        await expect(root.locator(".an-section")).to_have_count(1)
        await root.locator("button.an-count[data-lane=wait]").click()
        await expect(root.locator(".an-section")).to_have_count(3)
        assert await _fits(page, root)
        await browser.shot(page, f"{width}-agents-now-{'dark' if dark else 'light'}")

        await work.locator(".an-who").click()
        await expect(browser.window(page, "office").locator("dl.facts")).to_contain_text("На связи")
        await browser.window(page, "office").get_by_role("button", name="Закрыть карточку").click()
        await work.locator(".an-open").click()
        await expect(page.locator('[data-card="task:main:N-a"]')).to_be_visible()
        assert errors == []
    finally:
        await page.context.close()


async def test_nobody_works(served, chromium):
    """Во всей базе одна карточка с вопросом владельцу и одна свободная."""
    page, errors = await browser.open_console(chromium, served, 375, "#agents-now")
    try:
        root = browser.view(page, "agents-now")
        await expect(root.locator(".an-empty")).to_contain_text("Никто не работает. Свободных на связи: 0")
        await expect(root.locator(".an-section[data-lane=stuck]")).to_have_count(0)
        await expect(root.locator("button.an-count[data-lane=stuck]")).to_have_text("0 Застряло")
        await root.locator(".an-empty button").click()
        await expect(root.locator(".an-section[data-lane=none] .an-row")).to_have_count(1)
        assert errors == []
    finally:
        await page.context.close()


async def test_failed_source_keeps_other_sections_and_retry_reads_again(served, chromium, sqlite_db):
    await _seed(sqlite_db)

    async def broken(route) -> None:
        await route.fulfill(status=500, content_type="application/json", body=json.dumps({"detail": "Сбой"}))

    page, _ = await browser.open_console(chromium, served, 1280, "#agents-now")
    try:
        root = browser.view(page, "agents-now")
        await expect(root.locator(".an-section")).to_have_count(3)
        await page.route("**/console/api/stuck", broken)
        await page.reload(wait_until="domcontentloaded")
        stuck = root.locator(".an-section[data-lane=stuck]")
        await expect(stuck.locator(".an-missing")).to_contain_text("Нет данных: список застрявших")
        await expect(stuck).to_contain_text("Обновить журнал")
        await expect(root.locator(".an-section[data-lane=work] .an-row")).to_have_count(3)
        await expect(root.locator(".an-section[data-lane=wait] .an-row")).to_have_count(2)
        await page.unroute("**/console/api/stuck", broken)
        await stuck.get_by_role("button", name="Повторить").click()
        await expect(root.locator(".an-missing")).to_have_count(0)
    finally:
        await page.context.close()


async def test_lost_connection_keeps_rows_open_blocks_and_scroll(served, chromium, sqlite_db):
    await _seed(sqlite_db)
    page, _ = await browser.open_console(chromium, served, 375, "#agents-now")
    try:
        root = browser.view(page, "agents-now")
        free = root.locator("details[data-key=free]")
        await free.locator("summary").click()
        await expect(free).to_contain_text("Codex")
        await expect(root.locator(".an-fresh")).to_contain_text("обновлено")
        before = await root.evaluate("""node => {
          node.querySelector('.an-row').seen = true;
          node.scrollTop = 60;
          return node.scrollTop;
        }""")
        await page.route("**/console/api/**", lambda route: route.abort())
        await expect(root.locator(".an-fresh")).to_contain_text("нет связи", timeout=40000)
        await expect(root.locator(".an-row[data-lane=work]")).to_have_count(3)
        await expect(root.locator(".an-missing")).to_have_count(0)
        assert await root.evaluate("""node => [node.querySelector('.an-row').seen === true,
          node.querySelector('details[data-key=free]').open, node.scrollTop]""") == [True, True, before]
    finally:
        await page.context.close()


async def test_model_without_dom(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        result = await page.evaluate("""async () => {
          await (await import('./static/js/names.js')).refreshNames();
          const {buildNow, lasting} = await import('./static/js/views/agents-now-model.js');
          const now = Date.parse('2026-12-23T12:00:00Z');
          const at = '2026-12-23T12:00:00';
          const holder = {agent:'codex', session:'s'};
          const item = (task_id, extra) => ({room:'main', task_id, title:task_id, state:'in_progress',
            holder, progress_age_s:60, ...extra});
          const board = (...items) => ({generated_at:at, items});
          const run = (items, extra = {}, failed = []) =>
            buildNow({board:board(...items), agents:null, overview:null, stuck:null, activity:null, ...extra}, {now, failed});
          const lane = (m) => Object.keys(m.rows).filter(key => m.rows[key].length);
          const wait = (extra, more) => run([item('A', extra)], more).rows.wait[0];
          const session = (reference, extra) => ({reference, label:reference, alive:true, stale:false,
            status:'ready', cards_in_work:0, current_task:null, reported_at:at, ...extra});
          const agents = (...sessions) => ({accounts:[{label:null, windows:[
            {window:'5h', percent_used:31}, {window:'week', percent_used:62}], sessions}]});
          const task = {room:'main', task_id:'A', label:'A'};
          const offer = {items:[{id:'1', kind:'handoff_offer', at, room:'main', task_id:'A', title:'A',
            source:{agent:'claude'}, target:{agent:'dot'}}]};
          const linked = run([item('A')], {agents:agents(session('one', {current_task:task}), session('two'),
            session('three', {alive:false}), session('four', {status:'busy'}))});
          return {
            lasting: [30e3, 72e5 + 6e5, 27 * 36e5].map(ms => lasting(ms).replaceAll('\\u00a0', ' ')),
            empty: run([]).counts,
            closed: lane(run([item('A', {state:'done'}), item('B', {state:'cancelled'})])),
            work: lane(run([item('A')])),
            still: run([item('A', {progress_age_s:4000})]).rows.stuck[0].reason,
            limit: lane(run([item('A', {progress_age_s:4000})], {stuck:{after_s:7200, areas:{all:{items:[]}}}})),
            blocked: lane(run([item('A', {state:'blocked', holder:null})])),
            free: lane(run([item('A', {state:'unassigned', holder:null})])),
            offline: run([item('A', {progress_age_s:1800})], {agents:agents(session('one',
              {alive:false, current_task:task}))}).rows.stuck[0].reason,
            busyOffline: lane(run([item('A')], {agents:agents(session('one', {alive:false, current_task:task}))})),
            owner: wait({asks_owner:true, state:'needs_owner'}).target,
            handoff: wait({state:'handoff_pending'}, {activity:offer}).target,
            agent: wait({waits_for:{kind:'agent', agent:'dot', since:at}}).target,
            hidden: wait({state:'unassigned', holder:null, waits_for:{kind:'task'}}).target,
            named: run([item('A', {progress_age_s:4000, waits_for:{kind:'task', task_id:'B'}}),
              item('B', {title:'Другая'})]).rows.wait[0].target,
            moving: lane(run([item('A', {waits_for:{kind:'task', task_id:'B'}})])),
            time: wait({state:'waiting', waiting_until:'2026-12-23T13:00:00', waits_for:{kind:'time'}}).until - now,
            grouped: run([item('A'), item('B', {progress_age_s:5})]).rows.work.map(r => [r.taskId, r.more.length]),
            people: [linked.rows.work.map(r => r.name).sort(), linked.free.map(p => p.name), linked.away.map(p => p.name)],
            percent: linked.rows.work.find(r => r.name === 'one').limit.percent_used,
            missing: run([], {}, ['stuck']).missing,
            noBoard: lane(buildNow({board:null, agents:null, activity:null, stuck:null, overview:{executors:[
              {agent:'codex', session:'s', tasks:[{room:'main', task_id:'A', title:'A', last_progress_at:at}]}]}},
              {now, failed:['board']})),
            down: run([], {agents:{accounts:[], dispatcher:{alive:false, available:true, mode:'live', queue:2, pulse_at:at}}})
              .dispatcher,
          };
        }""")
        assert result["lasting"] == ["меньше минуты", "2 ч 10 мин", "1 д 3 ч"]
        assert result["empty"] == {"stuck": 0, "wait": 0, "work": 0, "none": 0}
        assert result["closed"] == []
        assert result["work"] == result["limit"] == result["moving"] == result["noBoard"] == ["work"]
        assert result["still"] == "нет движения"
        assert result["blocked"] == ["stuck"] and result["free"] == ["none"]
        assert result["offline"] == "исполнитель пропал" and result["busyOffline"] == ["work"]
        assert result["owner"] == "владельца"
        assert result["handoff"] == result["agent"] == "Дот"
        assert result["hidden"] == "другую карточку" and result["named"] == "карточку «Другая»"
        assert result["time"] == 3600_000
        assert result["grouped"] == [["B", 1]]
        assert result["people"] == [["four", "one"], ["two"], ["three"]]
        assert result["percent"] == 62
        assert result["missing"] == {"stuck": ["stuck"], "wait": [], "work": [], "people": [], "transfers": []}
        assert result["down"]["down"] and result["down"]["text"] == "рабочий · очередь 2"
        assert errors == []
    finally:
        await page.context.close()
