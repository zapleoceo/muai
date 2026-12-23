"""Карта Офиса по людям: каждый участник виден, портрет один, неизвестное названо словами."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from test_virtual_office_browser import _open

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
LONG = "Синтетический исполнитель с очень длинным именем и подписью окружения 20261224"
EMPTY = re.compile("null|undefined|NaN|Invalid Date")
NAMES = ["DOT", "Duet-1", "Duet-2", "Duet-3", "Claude-A", "Claude-B", "Codex-A", "Server-A", "Server-B", LONG]
AGENTS = ["dot", "claude-duet", "claude-duet", "claude-duet", "claude", "claude", "codex", "broker-claude", "broker-codex", "claude"]


def _iso(**ago):
    return (datetime.now(UTC) - timedelta(**ago)).isoformat()


def _card(key, title, agent, session, state="in_progress"):
    return {"room": "main", "task_id": key, "area": "personal", "title": title, "state": state, "state_label": "",
            "created_at": _iso(hours=3), "priority": 2, "asks_owner": False,
            "holder": {"agent": agent, "session": session, "lease_until": _iso(minutes=-10)}}


def _routes(count=len(NAMES), down=(), moves=None, twin=False):
    """Синтетический Офис: занятые, с проблемой, свободные, на паузе по квоте и держатель без регистрации."""
    cards = [
        _card("T-1", "Собрать отчёт по сверке операций за прошлую неделю", "claude", "Claude-A"),
        _card("T-2", "Проверить выкладку", "claude", "Claude-A"),
        _card("T-3", "Ждёт решения по доступу", "claude-duet", "Duet-1", "blocked"),
        _card("T-4", "Разобрать очередь", "broker-claude", "Server-A"),
        _card("T-5", "Работа без регистрации", "codex", "Нет в реестре"),
    ] if count else []

    def registration(n):
        known = n != 6
        return {"reference": f"ref-{n}", "alive": True, "label": NAMES[n], "raw_label": NAMES[n], "session_name": NAMES[n],
                "principal": AGENTS[n], "account": None, "runtime": "claude-code" if known else None,
                "machine": "Синтетика" if known else None, "status": "quota" if n == 5 else "ready", "status_source": "probe",
                "last_seen_at": _iso(seconds=20), "ready_until": None, "claimed_projects": [], "verified_projects": [],
                "configured_model": None, "quota_report": None, "passport": {},
                "activity": [{"at": _iso(minutes=m), "kind": "progress", "label": "Ход работы", "room": "main",
                              "task_id": "T-1", "title": "Сверка"} for m in (50, 18, 17, 3)] if n == 4 else []}

    async def agents(route):
        sessions = [{"reference": f"ref-{n}", "label": NAMES[n], "session_name": NAMES[n], "alive": True,
                     "model": None if n == 6 else "claude-opus-5-6", "effort": None if n == 6 else "high",
                     "status": "quota" if n == 5 else "ready", "stale": False, "reported_at": _iso(minutes=2),
                     "machine": "Синтетика", "runtime": "claude-code", "cards_in_work": 0, "subagents": 0,
                     "passport_missing": []} for n in range(count)]
        await route.fulfill(json={
            "generated_at": _iso(), "pulse_ttl_s": 600, "pulse_interval_s": 60, "stale_after_s": 900, "managed": [],
            "counters": {"total": count, "alive": count, "busy": 0, "unassigned_cards": 0},
            "accounts": [{"key": None, "windows": [{"window": "week", "percent_used": 91}], "sessions": sessions}],
            "dispatcher": {"available": True, "alive": True, "pulse_at": _iso(), "host": "server", "model_served": "haiku-fixture",
                           "last_result_at": _iso(minutes=1), "queue": 0, "misses": {}, "errors": [], "window_h": 24,
                           "mode": "live"}})

    async def overview(route):
        await route.fulfill(json={
            "generated_at": _iso(), "flow": [], "sla_days": [], "executors": [],
            "registrations": [registration(n) for n in range(count)] + ([
                {**registration(4), "reference": "ref-old", "last_seen_at": _iso(minutes=3)}] if twin else []),
            "role_activity": [{"role": "otk", "label": "ОТК", "model": "sonnet-fixture", "activity": [
                {"at": _iso(minutes=7), "kind": "done", "label": "Ответ получен", "title": "Проверка кода",
                 "room": None, "task_id": None}]}] if count else []})

    async def activity(route):
        def move(n, source, target, minutes):
            return {"id": f"event:{n}", "at": _iso(minutes=minutes), "kind": "handoff_accept", "label": "Передача принята",
                    "room": "main", "task_id": "T-1", "title": "Собрать отчёт", "source": source, "target": target}
        duet, lead = {"agent": "claude-duet", "session": "Duet-1"}, {"agent": "claude", "session": "Claude-A"}
        items = [
            move(1, {"agent": "dispatcher"}, lead, 2), move(2, duet, lead, 5), move(3, lead, duet, 6), move(4, duet, lead, 9),
            move(5, {"agent": "dot", "session": "DOT"}, duet, 11), move(6, lead, {"agent": "otk"}, 12),
            move(7, {"agent": "vera"}, {"agent": "finance"}, 13)] if count else []
        if moves is not None:
            items = [{**move(n, lead, {"agent": "pm"}, n), "kind": kind, "task_id": card}
                     for n, (kind, card) in enumerate(moves, 1)]
        await route.fulfill(json={"generated_at": _iso(), "broker": [], "items": items, "handoffs": items})

    async def board(route):
        await route.fulfill(json={"generated_at": _iso(), "items": cards, "cursor": 0, "completed_count": 0,
                                  "done_day": {"all": 0}, "done_projects": {}})

    async def failed(route):
        await route.fulfill(status=503, json={"detail": "Синтетический сбой"})

    answers = {"**/console/api/agents": agents, "**/console/api/overview": overview,
               "**/console/api/agents/activity": activity, "**/console/api/queue/board": board}
    return {pattern: failed if pattern.rsplit("/", 1)[1] in down else answer for pattern, answer in answers.items()}


OVERLAPS = """office => {
  const shown = el => { const s = getComputedStyle(el), r = el.getBoundingClientRect();
    return s.visibility !== 'hidden' && s.display !== 'none' && r.width > 0; };
  const nodes = [...office.querySelectorAll('.vo-node')].filter(shown);
  const parts = nodes.map(node => [...node.children].filter(shown).map(el => el.getBoundingClientRect()));
  const hops = [...office.querySelectorAll('.vo-hop')].filter(shown).map(el => [el.getBoundingClientRect()]);
  const cross = (a, b) => a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1;
  const all = [...parts, ...hops], bad = [];
  all.forEach((a, i) => all.slice(i + 1).forEach((b, j) => {
    if (a.some(x => b.some(y => cross(x, y)))) bad.push([i, i + 1 + j]); }));
  return bad;
}"""


@pytest.mark.parametrize("width", [320, 1280])
async def test_every_active_agent_is_on_the_map_with_its_facts(served, chromium, width):
    page, errors = await _open(chromium, served, width, {"inbox_error": False, "routes": _routes()})
    try:
        office = page.locator("#launcher .vo-office")
        people = office.locator(".vo-floor .vo-person")
        # Десять регистраций и держатель карточки, которого в реестре нет.
        await expect(people).to_have_count(11)

        def person(name):
            return people.filter(has=page.locator("b", has_text=re.compile(f"^{re.escape(name)}$")))

        lead = person("Claude-A")
        await expect(lead).to_have_attribute("data-state", "work")
        await expect(lead.locator(".vo-person-doing")).to_have_text("Собрать отчёт по сверке операций…")
        await expect(lead).to_contain_text("claude-opus-5-6 · claude-code")
        await expect(lead.locator(".vo-tasks b")).to_have_text("2")
        await expect(lead.locator(".vo-chart rect[data-empty=false]")).to_have_count(3)
        await expect(person("Claude-B")).to_contain_text("пауза по квоте")
        await expect(person("Duet-1")).to_have_attribute("data-state", "stuck")
        await expect(person("Duet-2")).to_contain_text("свободен")
        await expect(person("Duet-2").locator(".vo-chart")).to_have_count(0)
        await expect(person("Codex-A")).to_contain_text("модель не сообщена")
        await expect(person("Нет в реестре")).to_contain_text("Работа без регистрации")
        await expect(office.locator("[data-vo-room=otk]")).to_contain_text("sonnet-fixture")
        await expect(office.locator("[data-vo-room=pm]")).to_contain_text("нет данных")
        # У каждой картинки есть файл, у отдела и сессии разные лица, у DOT одно и то же.
        await expect(office.locator(".vo-floor .portrait img").first).to_be_visible()
        dot = await office.locator("[data-vo-room=dot] .portrait").get_attribute("data-portrait")
        assert dot == await person("DOT").locator(".portrait").get_attribute("data-portrait")

        faces = await people.locator(".portrait").evaluate_all("all => all.map(el => el.dataset.portrait)")
        assert len(faces) == len(set(faces))

        await office.locator("[data-vo-dept-open=duet]").click()
        await expect(office.locator("#vo-dept-detail")).to_contain_text("На связи: 3")
        await office.locator("#vo-dept-detail").press("Escape")

        if width == 1280:
            hop = office.locator(".vo-hop[data-from=duet][data-to=dev]")
            await expect(hop).to_have_text("→2")
            await expect(hop).to_be_visible()
        assert await office.evaluate(OVERLAPS) == []
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"virtual-office-people-{width}")

        panel = office.locator("#vo-dept-detail")
        for name in [*NAMES, "Нет в реестре"]:
            await person(name).click()
            await expect(panel.locator("h4")).to_have_text(name)
            await expect(panel).not_to_contain_text(EMPTY)
        for zone in await office.locator("[data-vo-dept-open]").all():
            await zone.focus()
            await page.keyboard.press("Enter")
            await expect(panel.locator("h4")).to_have_text(await zone.inner_text())
            await expect(panel).not_to_contain_text(EMPTY)
        await expect(office).not_to_contain_text(EMPTY)
        assert await browser.no_sideways_scroll(page)

        await lead.click()
        await expect(panel.locator(".vo-dept-leases .vo-card")).to_have_count(2)
        await expect(panel).to_contain_text("отдал 2 · получил 3")
        await expect(panel.locator("h4")).to_be_in_viewport()
        await page.wait_for_timeout(700)  # плавная прокрутка к панели
        await expect(panel.locator("h4")).to_be_in_viewport()
        await browser.shot(page, f"virtual-office-panel-{width}")
        await panel.locator("[data-vo-control=passport]").click()
        await page.wait_for_url("**/#agents-live")
        team = page.locator(".win[data-win=team]")
        await expect(team.locator(".am-selection h2")).to_have_text("Claude-A")
        face = await team.locator(".am-selection .portrait").get_attribute("data-portrait")
        assert face == await lead.locator(".portrait").get_attribute("data-portrait")
        await browser.shot(page, f"virtual-office-passport-{width}")
        assert not errors
    finally:
        await page.context.close()


async def test_free_needs_fresh_sessions_and_an_empty_office_says_so(served, chromium):
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": _routes(0)})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-floor > .vo-note")).to_have_text("Сейчас никого нет на связи.")
        await expect(office.locator(".vo-person")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()

    # Без паспортов сессий «свободен» не доказан.
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": _routes(down=("agents",))})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-person")).to_have_count(11)
        await expect(office.locator(".vo-floor > .vo-note")).to_have_text("Сессии: нет данных. ")
        await expect(office.locator(".vo-person[data-state=free]")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()


async def test_missing_portrait_is_asked_once_and_leaves_initials(served, chromium):
    asked = []

    async def absent(route):
        asked.append(route.request.url)
        await route.fulfill(status=404)

    routes = {**_routes(), "**/console/library/avatars/**": absent}
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-person")).to_have_count(11)
        await expect(office.locator("[data-vo-room=otk] .portrait")).to_have_text("ОТ")
        await office.locator("[data-vo-control=refresh]").click()
        await expect(office.locator("[data-vo-control=refresh]")).to_be_enabled()
        await office.locator("[data-vo-dept-open=dev]").click()
        await expect(office.locator(".portrait img")).to_have_count(0)
        assert asked and len(asked) == len(set(asked))
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("moves,line,sent", [
    ([("question", "T-1"), ("request", "T-2")], None, None),
    ([("handoff_offer", "T-2"), ("handoff_accept", "T-1")], "→2", "отдал 2"),
    ([("handoff_accept", "T-1"), ("handoff_offer", "T-1"), ("question", "T-1")], "→1", "отдал 1"),
])
async def test_only_handoffs_are_counted_and_each_card_separately(served, chromium, moves, line, sent):
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": _routes(moves=moves)})
    try:
        office = page.locator("#launcher .vo-office")
        # Журнал уже на экране: отсутствие линии ниже — это ответ, а не ожидание.
        await expect(office.get_by_text("Claude-A → Координация")).to_have_count(len(moves))
        hop = office.locator(".vo-hop[data-from=dev][data-to=pm]")
        await expect(hop).to_have_count(1 if line else 0)
        await expect(office.locator(".vo-link")).to_have_count(1 if line else 0)
        await office.locator(".vo-person", has_text="Claude-A").click()
        panel = office.locator("#vo-dept-detail")
        await expect(panel.locator("h4")).to_have_text("Claude-A")
        if line:
            await expect(hop).to_have_text(line)
            await expect(panel).to_contain_text(sent)
        else:
            await expect(panel).not_to_contain_text("Передачи за час")
        assert not errors
    finally:
        await page.context.close()


async def test_a_session_that_came_back_without_resume_is_one_row(served, chromium):
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": _routes(twin=True)})
    try:
        people = page.locator("#launcher .vo-office .vo-floor .vo-person")
        await expect(people).to_have_count(11)
        lead = people.filter(has_text="Claude-A")
        await expect(lead).to_have_count(1)
        await expect(lead).to_have_attribute("data-state", "work")
        await expect(lead).to_contain_text("claude-opus-5-6")
        assert not errors
    finally:
        await page.context.close()
