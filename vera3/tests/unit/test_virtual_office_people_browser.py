"""Карта Офиса по людям: каждый участник виден, портрет один, неизвестное названо словами."""
from __future__ import annotations

import asyncio
import contextlib
import re
from datetime import UTC, datetime, timedelta
from json import dumps

import pytest
import test_console_browser as browser
from dashboard.console.pages import STATIC_VERSION
from playwright.async_api import Error, expect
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
        {**_card("T-4", "Разобрать очередь", "broker-claude", "Server-A"), "asks_owner": True},
        _card("T-5", "Работа без регистрации", "codex", "Нет в реестре"),
    ] if count else []

    def registration(n):
        known = n != 6
        return {"reference": f"ref-{n}", "alive": True, "presence": "working" if n in (1, 4, 7) else "free",
                "label": NAMES[n], "raw_label": NAMES[n], "session_name": NAMES[n],
                "principal": AGENTS[n], "account": None, "runtime": "claude-code" if known else None,
                "machine": "Синтетика" if known else None, "status": "quota" if n == 5 else "ready", "status_source": "probe",
                "last_seen_at": _iso(seconds=20), "ready_until": None, "claimed_projects": [], "verified_projects": [],
                "configured_model": None, "quota_report": None, "passport": {},
                "activity": [{"at": _iso(minutes=m), "kind": "progress", "label": "Ход работы", "room": "main",
                              "task_id": "T-1", "title": "Сверка"} for m in (50, 18, 17, 3)] if n == 4 else []}

    async def agents(route):
        sessions = [{"reference": f"ref-{n}", "label": NAMES[n], "session_name": NAMES[n], "alive": True, "presence": "free",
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
                    "room": "main", "task_id": "T-1", "title": "Собрать отчёт", "offer_id": f"offer-{n}", "source": source, "target": target}
        duet, lead = {"agent": "claude-duet", "session": "Duet-1"}, {"agent": "claude", "session": "Claude-A"}
        items = [
            move(1, {"agent": "dispatcher"}, lead, 2), move(2, duet, lead, 5), move(3, lead, duet, 6), move(4, duet, lead, 9),
            move(5, {"agent": "dot", "session": "DOT"}, duet, 11), move(6, lead, {"agent": "otk"}, 12),
            move(7, {"agent": "vera"}, {"agent": "finance"}, 13)] if count else []
        if moves is not None:
            items = [{**move(n, lead, {"agent": "pm"}, n), "kind": kind, "task_id": card, "offer_id": offer}
                     for n, (kind, card, offer) in enumerate(moves, 1)]
        for item in items:
            item["public_route"] = {key: item[key] for key in ("room", "task_id", "title")}
        await route.fulfill(json={"generated_at": _iso(), "broker": [], "items": items, "handoffs": items,
                                  "transfers": [item for item in items if item["kind"] in ("handoff_accept", "offer_accepted")]})

    async def board(route):
        for card in cards:
            if card["task_id"] in {"T-1", "T-2"}:
                card["public_route"] = {key: card[key] for key in ("room", "task_id", "title")}
        await route.fulfill(json={"generated_at": _iso(), "items": cards, "cursor": 0, "completed_count": 0,
                                  "done_day": {"all": 0}, "done_projects": {}})

    async def no_changes(route):
        # Без подмены изменения доски отвечает настоящий сервер, и к людям добавляется держатель карточки из общих данных.
        await route.fulfill(json={"generated_at": _iso(), "items": [], "removed": [], "cursor": 0,
                                  "completed_count": 0, "done_day": {}, "done_projects": {}})

    async def names(route):
        # Книга имён: свои подписи тестовых сессий, как их вернул бы сервер.
        await route.fulfill(json={f"{agent}/{name.lower()}": name for name in (*NAMES, "Новая сессия", "Нет в реестре")
                                  for agent in ("dot", "claude-duet", "claude", "codex")} | {"claude": "Claude"})

    async def failed(route):
        await route.fulfill(status=503, json={"detail": "Синтетический сбой"})

    answers = {"**/console/api/names": names, "**/console/api/agents*": agents, "**/console/api/overview*": overview,
               "**/console/api/agents/activity": activity, "**/console/api/queue/board": board,
               "**/console/api/queue/changes*": no_changes}
    return {pattern: failed if pattern.rsplit("/", 1)[1].rstrip("*") in down else answer for pattern, answer in answers.items()}


OVERLAPS = """office => {
  const boxes = [...office.querySelectorAll('.vo-station, .vo-person')].map(el => el.getBoundingClientRect());
  const cross = (a, b) => a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1;
  return boxes.flatMap((a, i) => boxes.slice(i + 1).flatMap((b, j) => cross(a, b) ? [[i, i + 1 + j]] : []));
}"""


@pytest.mark.parametrize("width", [320, 1280])
async def test_every_active_agent_is_on_the_map_with_its_facts(served, chromium, width):
    page, errors = await _open(chromium, served, width, {"inbox_error": False, "routes": _routes()})
    try:
        office = page.locator("#launcher .vo-office")
        people = office.locator(".vo-hall .vo-person")
        # Десять регистраций и держатель карточки, которого в реестре нет.
        await expect(people).to_have_count(11)

        def person(name):
            return people.filter(has=page.locator("b", has_text=re.compile(f"^{re.escape(name)}$")))

        lead = person("Claude-A")
        await expect(lead).to_have_attribute("data-state", "work")
        await expect(lead.locator(".vo-person-doing")).to_have_text("Собрать отчёт по сверке операций…")
        await expect(lead.locator(".vo-tasks [title^='в работе: 2']")).to_have_count(1)
        # Справа от портрета только имя и карточка; состояние точкой под ним, модель и отметки в панели.
        assert (await lead.locator(".vo-person-text").inner_text()).strip() == "Claude-A"
        await expect(lead.locator(".vo-person-doing")).to_be_hidden()
        await expect(lead.locator(".vo-under .vo-state")).to_have_attribute("title", re.compile("^работает"))
        # The scroll or scene may move between two Playwright calls.
        assert await lead.evaluate("""el => {
          const dot = el.querySelector('.vo-under').getBoundingClientRect();
          const face = el.querySelector('.portrait').getBoundingClientRect();
          return dot.top >= face.bottom;
        }""")
        await expect(lead.locator(".vo-tasks b")).to_have_text("2")
        # Полный смысл остаётся в панели; на фиксированном месте видны только номера и времена.
        assert await lead.evaluate("""el => {
          const seat=el.closest('[data-seat]');
          const box=seat.getBoundingClientRect();
          return seat.offsetWidth===216 && [...seat.querySelectorAll('[data-vo-card]')].every(s=>{
            const r=s.getBoundingClientRect(); return r.left>=box.left-1 && r.right<=box.right+1;
          });
        }""")
        await expect(person("Claude-B")).to_contain_text("пауза по квоте")
        await expect(person("Duet-1")).to_have_attribute("data-state", "stuck")
        await expect(person("Duet-2")).to_contain_text("свободен")
        await expect(person("Нет в реестре")).to_contain_text("Работа без регистрации")
        # Владелец не агент: фигуры нет, вопрос к нему виден у того, кто ждёт ответа.
        await expect(office.locator("[data-vo-station=owner]")).to_have_count(0)
        await expect(person("Server-A").locator(".vo-tasks i[data-s=asks]")).to_have_text("?")
        # Разработчики — силуэты семейства; DOT и Duet сохраняют собственные лица.
        face = {name: await person(name).locator(".portrait").get_attribute("data-portrait")
                for name in ("Claude-A", "Claude-B", "DOT", "Duet-1", "Codex-A")}
        assert face == {"Claude-A": None, "Claude-B": None, "DOT": "stik", "Duet-1": "mentor", "Codex-A": None}
        await expect(person("Claude-A").locator(".vo-plate")).to_have_text("Opus 5.6")
        await expect(person("Codex-A").locator(".vo-plate")).to_have_text("модель не сообщена")
        await expect(office.locator("[data-vo-station=dispatch] .portrait")).to_have_attribute("data-portrait", "face-haiku")
        await expect(office.locator("[data-vo-station=watch] [data-bot=watch]")).to_have_count(1)
        await expect(office.locator("[data-vo-station=vera] .portrait")).to_have_attribute("data-maker", "none")
        await expect(office.locator("[data-vo-station=check] .portrait")).to_have_attribute("data-portrait", "face-sonnet")
        await expect(office.locator("[data-vo-station=pm] .portrait")).to_have_attribute("data-maker", "none")
        await expect(person("Claude-A").locator(".portrait img")).to_have_count(0)
        await expect(person("Claude-A").locator(".vo-developer")).to_have_attribute("data-maker", "claude")

        assert await office.evaluate(OVERLAPS) == []
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"virtual-office-people-{width}")

        panel = office.locator("#vo-dept-detail")
        for name in [*NAMES, "Нет в реестре"]:
            await person(name).click()
            await expect(panel.locator("h4")).to_have_text(name)
            await expect(panel).not_to_contain_text(EMPTY)
        for zone in await office.locator("[data-vo-station]").all():
            await zone.focus()
            await page.keyboard.press("Enter")
            await expect(panel.locator("h4")).to_have_text(await zone.locator(".vo-plaque b").inner_text())
            await expect(panel).not_to_contain_text(EMPTY)
        await expect(office).not_to_contain_text(EMPTY)
        assert await browser.no_sideways_scroll(page)

        await person("Codex-A").click()
        await expect(panel).to_contain_text("сессия не сообщила")
        await expect(panel.locator(".vo-chart")).to_have_count(0)
        await lead.click()
        await expect(panel.locator(".vo-developer")).to_have_attribute("data-maker", "claude")
        assert await office.locator(".vo-scene [data-tray]").evaluate_all(
            "ports => ports.length > 0 && ports.every(p => "
            "getComputedStyle(p).visibility === 'hidden' && p.offsetWidth > 0)"
        )
        await expect(panel).to_contain_text("claude-opus-5-6")
        await expect(panel.locator(".vo-chart rect[data-empty=false]")).to_have_count(3)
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
        assert face == "face-opus"
        await expect(lead.locator(".vo-developer")).to_have_attribute("data-maker", "claude")
        await browser.shot(page, f"virtual-office-passport-{width}")
        assert not errors
    finally:
        await page.context.close()


async def test_passport_opens_while_other_parts_are_silent(served, chromium):
    """Паспорт ждёт только ту часть, где лежит запись: сессия в Офисе, должность в списке должностей."""
    routes, silent, roles = _routes(), asyncio.Event(), asyncio.Event()
    base = routes["**/console/api/agents*"]

    async def agents(route):
        async def answer(json):
            await route.fulfill(json={**json, "managed": [{"id": "pm", "name": "Служба PM", "queue_name": "agent.pm"}]})
        await base(type("Relay", (), {"fulfill": staticmethod(answer)}))

    def held(gate):
        async def handler(route):
            await gate.wait()
            with contextlib.suppress(Error):  # срок части вышел или страница закрыта
                await route.continue_()
        return handler

    routes |= {"**/console/api/agents*": agents, "**/console/api/agents/roles": held(roles)}
    routes |= {re.compile(rf"/console/api/{part}(\?|$)"): held(silent)
               for part in ("finance/financier", "sniffer/chain", "vera/hub/admin")}
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    try:
        office, team = page.locator("#launcher .vo-office"), page.locator(".win[data-win=team]")
        await office.locator(".vo-person", has=page.locator("b", has_text=re.compile("^Claude-A$"))).click()
        await office.locator("#vo-dept-detail [data-vo-control=passport]").click()
        title = team.locator(".am-selection h2")
        await expect(title).to_have_text("Claude-A")
        await expect(team.locator("[data-key='extras-waiting']")).to_contain_text("Финансист")

        await team.get_by_role("button", name="Закрыть").first.click()
        await office.locator("[data-vo-station=pm]").click()
        await office.locator("#vo-dept-detail [data-vo-control=passport]").click()
        await expect(team.locator(".ag-screen")).to_be_visible()
        await expect(title.filter(has_text="Служба PM")).to_have_count(0)
        roles.set()
        await expect(title).to_have_text(re.compile("проект|PM", re.I))
        assert not errors
    finally:
        silent.set()
        roles.set()
        await page.context.close()


@pytest.mark.parametrize("early", [True, False])
async def test_lost_board_change_does_not_hide_the_board(served, chromium, early):
    """Не прочитались изменения: люди и карточки на месте. Не прочиталась вся доска: неизвестно."""
    down, routes = {"changes"} if early else set(), _routes()
    board, changes = routes["**/console/api/queue/board"], routes["**/console/api/queue/changes*"]

    def breakable(name, answer):
        async def handler(route):
            await (route.fulfill(status=503, json={"detail": "Синтетический сбой"}) if name in down else answer(route))
        return handler

    routes |= {"**/console/api/queue/board": breakable("board", board),
               "**/console/api/queue/changes*": breakable("changes", changes)}
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    store = f'import("/console/static/{STATIC_VERSION}/js/store.js")'
    try:
        people = page.locator("#launcher .vo-office .vo-hall .vo-person")
        await expect(people).to_have_count(11)
        down.add("changes")
        assert await page.evaluate(f"""{store}.then(async ({{store}}) => {{
          await store.topic("tasks", "next"); const {{error, lost}} = store.get("tasks"); return [!!error, lost]; }})""") == [True, False]
        await expect(people).to_have_count(11)
        await expect(people.filter(has_text="Собрать отчёт")).to_have_count(1)
        down.add("board")
        await page.evaluate(f'{store}.then(({{store}}) => store.refresh("tasks"))')
        await expect(people.filter(has_text="Собрать отчёт")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()


async def test_board_closed_by_a_refusal_stays_closed_until_a_good_read(served, chromium):
    """403 убирает доску. Следующий сбой 503 её не возвращает, возвращает удачное чтение."""
    answers, routes = {"status": 200}, _routes()
    changes = routes["**/console/api/queue/changes*"]

    async def refusing(route):
        status = answers["status"]
        await (changes(route) if status == 200 else route.fulfill(status=status, json={"detail": "Синтетический отказ"}))

    routes["**/console/api/queue/changes*"] = refusing
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    store = f'import("/console/static/{STATIC_VERSION}/js/store.js")'
    try:
        card = page.locator("#launcher .vo-office .vo-hall .vo-person").filter(has_text="Собрать отчёт")
        await expect(card).to_have_count(1)
        for status, shown in ((403, 0), (503, 0), (200, 1)):
            answers["status"] = status
            await page.evaluate(f'{store}.then(({{store}}) => store.topic("tasks", "s{status}"))')
            await expect(card).to_have_count(shown)
            state = await page.evaluate(f'{store}.then(({{store}}) => store.get("tasks").denied)')
            assert state is (shown == 0)
        assert not errors
    finally:
        await page.context.close()


async def test_free_needs_fresh_sessions_and_an_empty_office_says_so(served, chromium):
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": _routes(0)})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-hall > .vo-note")).to_have_text("Сейчас никого нет на связи.")
        await expect(office.locator(".vo-person")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()

    # Без паспортов сессий «свободен» не доказан.
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": _routes(down=("agents",))})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-person")).to_have_count(11)
        await expect(office.locator(".vo-hall > .vo-note")).to_have_text("Сессии: нет данных.")
        await expect(office.locator(".vo-person[data-state=free]")).to_have_count(0)
        assert not errors
    finally:
        await page.context.close()


async def test_only_the_live_signal_names_a_state_and_silence_shows_the_last_trace(served, chromium):
    """Карточка в работе не доказывает, что исполнитель работает. Без сигнала видны последнее действие и время."""
    routes, silent = _routes(), {4: "unknown", 7: "offline"}
    base = routes["**/console/api/overview*"]

    async def overview(route):
        async def answer(json):
            for n, presence in silent.items():
                json["registrations"][n] |= {"alive": False, "presence": presence, "last_seen_at": _iso(minutes=20)}
            await route.fulfill(json=json)
        await base(type("Relay", (), {"fulfill": staticmethod(answer)}))

    routes["**/console/api/overview*"] = overview
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    try:
        office = page.locator("#launcher .vo-office")

        def person(name):
            return office.locator(".vo-hall .vo-person").filter(
                has=page.locator("b", has_text=re.compile(f"^{re.escape(name)}$")))

        for name, word in (("Claude-A", "передал задачу .+ назад"), ("Server-A", "не на связи"), ("Duet-2", "свободен"),
                           ("Нет в реестре", "сигнала нет")):
            await expect(person(name).locator(".vo-state")).to_have_attribute("title", re.compile("^" + word))
        for name in ("Claude-A", "Server-A", "Нет в реестре"):
            await expect(person(name)).to_have_attribute("data-state", "unknown")
            await expect(person(name).locator("..")).to_have_attribute("data-presence", "unknown")
        # Заголовок группы не подменяет последний подтверждённый след участника.
        await expect(office.locator(".vo-current-state, .vo-person, [data-vo-station]").filter(
            has_text=re.compile("неизвестно", re.I),
        )).to_have_count(0)
        await expect(office.locator("[data-key=presence-unknown] h4")).to_contain_text("Состояние неизвестно")

        # Открытый участник замолчал и ушёл со сцены: молчание не названо отключением.
        await person("Duet-2").click()
        silent[2] = "unknown"
        await page.evaluate(f'import("/console/static/{STATIC_VERSION}/js/store.js").then(m => m.invalidate())')
        await office.locator("[data-vo-control=refresh]").click()
        await expect(person("Duet-2")).to_have_count(0)
        panel = office.locator("#vo-dept-detail")
        await expect(panel).to_contain_text("был на связи")
        await expect(panel).not_to_contain_text("не на связи")
        assert not errors
    finally:
        await page.context.close()


async def test_quiet_office_still_shows_who_works_with_whom_and_whose_limit_is_out(served, chromium):
    """Линия стоит на месте и в тихое время. С исчерпанным лимитом исполнитель не «свободен»."""
    routes = _routes()
    base = routes["**/console/api/agents*"]

    async def agents(route):
        async def answer(json):
            sessions = json["accounts"][0]["sessions"]
            json["accounts"] = [
                {"key": None, "windows": [{"window": "week", "percent_used": used, "resets_at": resets}], "sessions": [
                    s for s in sessions if s["session_name"] in names]}
                for used, resets, names in ((100, _iso(hours=-5), ("Duet-2",)), (100, _iso(hours=1), ("Duet-3",)),
                                            (20, None, set(NAMES) - {"Duet-2", "Duet-3"}))]
            await route.fulfill(json=json)
        await base(type("Relay", (), {"fulfill": staticmethod(answer)}))

    async def activity(route):
        def move(n, card, source, target):
            return {"id": f"event:{n}", "at": _iso(hours=20 + n), "kind": "handoff_accept", "label": "Передача принята", "room": "main",
                    "public_route": {"room": "main", "task_id": card, "title": "Давняя работа"},
                    "task_id": card, "title": "Давняя работа", "offer_id": f"o-{n}", "source": source, "target": target}
        duet, lead = {"agent": "claude-duet", "session": "Duet-1"}, {"agent": "claude", "session": "Claude-A"}
        await route.fulfill(json={"generated_at": _iso(), "broker": [], "items": [], "handoffs": [], "transfers": [
            move(1, "T-9", {"agent": "dot", "session": "DOT"}, {"agent": "otk"}),
            move(2, "T-8", lead, {"agent": "codex", "session": "Codex-A"}),
            move(3, "T-1", duet, lead)]})

    routes |= {"**/console/api/agents*": agents, "**/console/api/agents/activity": activity}
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    try:
        office = page.locator("#launcher .vo-office")

        def person(name):
            return office.locator(".vo-hall .vo-person").filter(
                has=page.locator("b", has_text=re.compile(f"^{re.escape(name)}$")))

        await expect(person("Duet-2")).to_have_attribute("data-state", "stuck")
        await expect(person("Duet-2").locator(".vo-person-doing")).to_have_text(re.compile(r"лимит до \d\d\.\d\d, \d\d:\d\d"))
        await expect(person("Duet-3")).to_have_attribute("data-state", "free")
        # Claude-A взял текущую карточку у Duet-1, поэтому его прежняя передача Codex-A линией не стоит.
        assert set(await office.locator(".vo-links path").evaluate_all("paths => paths.map(p => p.dataset.link)")) == {
            'person:["claude","Claude-A"] person:["claude-duet","Duet-1"]', 'check person:["dot","DOT"]'}
        await expect(office.locator(".vo-feed")).to_have_count(0)
        await expect(office.locator(".vo-sheet, [data-arrived]")).to_have_count(0)
        await page.wait_for_function("""() => {
          const stage=document.querySelector('#launcher .vo-office .vo-stage');
          return stage && stage.getAnimations({subtree:true}).every(a => a.animationName === 'vo-matrix-stream' && a.effect.target.closest('[data-state=work]'));
        }""", timeout=6000)  # В тихой сцене матрица движется только у подтверждённо работающего.
        assert await office.locator(".vo-stage").evaluate("""el => el.getAnimations({subtree:true})
          .filter(a => a.animationName !== 'vo-matrix-stream' || !a.effect.target.closest('[data-state=work]'))
          .map(a => [a.animationName, a.effect.target.className, a.transitionProperty])""") == []
        await browser.shot(page, "virtual-office-links-1280")
        await person("Claude-A").click()
        await expect(office.locator("#vo-dept-detail dt:text-is('Задачу передал') + dd")).to_contain_text("Duet-1")
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 768, 1280])
async def test_blocks_below_stay_in_place_while_the_canvas_fills(served, chromium, width):
    """Место под полотно занято до ответа источников: при первом входе примерно, дальше по прошлой высоте."""
    gate = asyncio.Event()

    def held(handler):
        async def wait(route):
            await gate.wait()
            await handler(route)
        return wait

    page, errors = await _open(chromium, served, width, {
        "inbox_error": False, "routes": {pattern: held(handler) for pattern, handler in _routes().items()}})
    office, people = page.locator("#launcher .vo-office"), page.locator("#launcher .vo-hall .vo-person")

    async def below():
        return await office.evaluate("el => el.nextElementSibling.getBoundingClientRect().top - el.getBoundingClientRect().top")

    async def shift():
        gate.clear()
        await expect(office.locator(".vo-blank")).to_have_count(4)
        before = await below()
        gate.set()
        await expect(people).to_have_count(11)
        await expect(office.locator("[data-state=loading]")).to_have_count(0)
        await page.wait_for_timeout(500)
        return abs(await below() - before)

    try:
        first = await shift()
        gate.clear()
        await page.reload()
        again = await shift()
        assert first < 400 and again < 40, (first, again)
        assert not errors
    finally:
        gate.set()
        await page.context.close()


async def test_missing_portrait_is_asked_once_and_leaves_a_fallback(served, chromium):
    asked = []

    async def absent(route):
        asked.append(route.request.url)
        await route.fulfill(status=404)

    routes = {**_routes(), "**/console/library/avatars/**": absent}
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-person")).to_have_count(11)
        await expect(office.locator(".vo-person", has_text="Claude-A").locator(".vo-matrix-dot").first).to_be_visible()
        await expect(office.locator(".vo-person", has_text="Codex-A").locator(".portrait svg")).to_have_count(1)
        await expect(office.locator(".vo-person", has_text="Codex-A").locator(".vo-matrix-dot")).to_have_count(0)
        await office.locator("[data-vo-control=refresh]").click()
        await expect(office.locator("[data-vo-control=refresh]")).to_be_enabled()
        await expect(office.locator(".portrait img")).to_have_count(0)
        assert asked and len(asked) == len(set(asked))
        assert not errors
    finally:
        await page.context.close()


async def test_one_table_gives_the_face_of_every_model(served, chromium):
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": _routes(0)})
    try:
        found = await page.evaluate("""async () => {
          const {familyOf, modelTitle} = await import("/console/static/js/faces.js");
          return ["claude-opus-5-5", "claude-opus-5-6", "claude-haiku-5-20260101", "gpt-6.1-sol", "gpt-6.1-astra", "gpt-5-codex",
            "gemini-3.5-flash-lite", "vendor/other-model", null].map(m => [familyOf(m)?.id ?? null, familyOf(m)?.maker ?? null, modelTitle(m)]);
        }""")
        assert found == [["opus", "claude", "Opus 5.5"], ["opus", "claude", "Opus 5.6"], ["haiku", "claude", "Haiku 5"],
                         ["sol", "gpt", "Sol 6.1"], ["astra", "gpt", "Astra 6.1"], ["gpt", "gpt", "GPT 5"],
                         ["gemini", "gemini", "Gemini 3.5"], [None, None, "other-model"], [None, None, None]]
        assert not errors
    finally:
        await page.context.close()


@pytest.mark.parametrize("moves,sent", [
    ([("question", "T-1", None), ("request", "T-2", None)], None),
    ([("handoff_accept", "T-2", "a"), ("handoff_accept", "T-1", "b")], "отдал 2 · получил 0 · по"),
    ([("handoff_accept", "T-1", "a"), ("handoff_offer", "T-1", "a"), ("question", "T-1", None)], "отдал 1 · получил 0 · по"),
    # Предложение без принятия — не передача.
    ([("handoff_offer", "T-1", "a")], "отдал 0 · получил 0 · предложил 1"),
    # На границе часа: принятие старого предложения и новое предложение той же карточки.
    ([("offer_sent", "T-1", "new"), ("offer_accepted", "T-1", "old")], "отдал 1 · получил 0 · предложил 1"),
    # Без номера предложения связь не доказана: ни приём, ни предложение передачей не считаются.
    ([("handoff_accept", "T-1", None), ("handoff_offer", "T-1", None)], "отдал 0 · получил 0 · без номера 2"),
])
async def test_only_an_acceptance_with_the_same_offer_id_is_a_handoff(served, chromium, moves, sent):
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": _routes(moves=moves)})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-feed")).to_have_count(0)
        await office.locator(".vo-person", has_text="Claude-A").click()
        panel = office.locator("#vo-dept-detail")
        await expect(panel.locator("h4")).to_have_text("Claude-A")
        if sent:
            await expect(panel).to_contain_text(sent)
        else:
            await expect(panel).not_to_contain_text("Передачи за час")
        assert not errors
    finally:
        await page.context.close()


async def test_a_session_that_came_back_without_resume_is_one_row(served, chromium):
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": _routes(twin=True)})
    try:
        people = page.locator("#launcher .vo-office .vo-hall .vo-person")
        await expect(people).to_have_count(11)
        lead = people.filter(has_text="Claude-A")
        await expect(lead).to_have_count(1)
        await expect(lead).to_have_attribute("data-state", "work")
        await expect(lead).to_have_attribute("data-vo-person", re.compile("ref-4"))
        assert not errors
    finally:
        await page.context.close()


def _held(agent, session, reference=None):
    card = _card("T-1", "Передаваемая карточка", agent, session)
    card["holder"]["reference"] = reference
    return card


@pytest.mark.parametrize("before,after,owner", [
    (("claude", "Claude-A", "ref-4"), ("codex", "Codex-A", "ref-6"), "Codex-A"),
    (("claude", "Claude-A", None), ("codex", "Codex-A", None), "Codex-A"),
    # Аренда без имени сессии: участника называет только регистрация.
    (("claude", None, "ref-4"), ("claude", None, "ref-5"), "Claude-B"),
    (("claude", "Claude-A", "ref-4"), ("codex", "Новая сессия", "ref-new"), "Новая сессия"),
    (("claude", None, "ref-4"), ("claude", None, "ref-new"), "Claude"),
])
async def test_board_moves_a_card_while_the_overview_is_still_old(served, chromium, before, after, owner):
    routes, now = _routes(), {"holder": before}

    async def board(route):
        await route.fulfill(json={"generated_at": _iso(), "items": [_held(*now["holder"])], "cursor": 0,
                                  "completed_count": 0, "done_day": {"all": 0}, "done_projects": {}})

    async def overview(route):
        async def answer(json):
            json["registrations"] = [{**r, "presence": "free"} for r in json["registrations"]]
            json["executors"] = [{
                "agent": before[0], "session": before[1], "online": True, "confirmed": True, "assigned": [], "state": "busy",
                "last_seen_at": _iso(seconds=9), "done_7d": 0, "registration_reference": "ref-4",
                "tasks": [{"room": "main", "task_id": "T-1", "title": "Передаваемая карточка"}]}]
            await route.fulfill(json=json)
        await base(type("Relay", (), {"fulfill": staticmethod(answer)}))

    base = routes["**/console/api/overview*"]
    routes |= {"**/console/api/queue/board": board, "**/console/api/overview*": overview}
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    try:
        people = page.locator("#launcher .vo-office .vo-hall .vo-person")

        def person(name):
            return people.filter(has=page.locator("b", has_text=re.compile(f"^{re.escape(name)}$")))

        await expect(person("Claude-A").locator(".vo-person-doing")).to_have_text("Передаваемая карточка")
        now["holder"] = after
        await page.locator("#launcher [data-vo-control=refresh]").click()
        await expect(person(owner).locator(".vo-person-doing")).to_have_text("Передаваемая карточка")
        await expect(person("Claude-A")).to_have_attribute("data-state", "free")
        await expect(people.filter(has_text="Передаваемая карточка")).to_have_count(1)
        await expect(page.locator("#launcher .vo-news")).to_contain_text("«Передаваемая карточка»: ")
        assert not errors
    finally:
        await page.context.close()


# Поля, без которых ответ неполный.
NEEDED = {"queue/board": ["items"], "overview": ["registrations"], "agents": ["accounts"],
          "agents/activity": ["handoffs"], "inbox": ["counts"]}


@pytest.mark.parametrize("fault", ["нет данных", "устарели", "неполные", "сбой"])
async def test_unknown_is_never_shown_as_confirmed(served, chromium, fault):
    """Держатель, передачи, активность и счётчики: после показа живых данных источник портится по очереди."""
    routes = _routes(moves=[("handoff_accept", "T-1", "a"), ("handoff_offer", "T-1", "b"), ("handoff_accept", "T-2", None)])
    broken = set()

    async def inbox(route):
        await route.fulfill(json={"etag": "e", "items": [], "next": None, "clarifications": [],
                                  "counts": {"undecided": 3, "pending_undecided": 3, "waiting_decision": 0}, "owners": {}, "sources": [], "projects": [], "sla": {}})

    routes[re.compile(r"/console/api/inbox(?:\?|$)")] = inbox

    def spoiled(source, answer):
        async def handler(route):
            async def fulfill(json):
                if source in broken:
                    if fault == "сбой":
                        await route.fulfill(status=503, json={"detail": "Синтетический сбой"})
                        return
                    if fault == "нет данных":
                        json = None
                    elif fault == "устарели" and source == "inbox":
                        return  # времени в ответе нет: устаревает прочитанное, пока новое не пришло
                    elif fault == "устарели":
                        json = {**json, "generated_at": _iso(minutes=10)}
                    else:
                        json = {key: value for key, value in json.items() if key not in NEEDED[source]}
                await route.fulfill(content_type="application/json", body=dumps(json))
            await answer(type("Relay", (), {"fulfill": staticmethod(fulfill), "request": route.request}))
        return handler

    routes = {pattern: spoiled("inbox" if answer is inbox else pattern.split("/api/")[1].rstrip("*"), answer)
              for pattern, answer in routes.items()}

    async def no_delta(route):
        await route.fulfill(status=503, json={"detail": "Правки доски в этой проверке не нужны"})

    routes[re.compile(r"/console/api/queue/changes(?:\?|$)")] = no_delta
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    try:
        office = page.locator("#launcher .vo-office")
        people = office.locator(".vo-hall .vo-person")
        lead = people.filter(has=page.locator("b", has_text=re.compile("^Claude-A$")))
        numbers = {key: office.locator(f"[data-vo-metric={key}] strong") for key in ("total", "problems")}
        entry, release = (office.locator(f"[data-vo-station={key}]") for key in ("in", "done"))
        panel = office.locator("#vo-dept-detail")

        async def healthy():
            await expect(people).to_have_count(11)
            await expect(lead).to_have_attribute("data-state", "work")
            await expect(entry.locator("strong")).to_have_text("3")
            await expect(numbers["total"]).to_have_text("5")
            await expect(release).to_contain_text("за сутки закрыто 0")
            await expect(panel).to_contain_text("отдал 1 · получил 0 · предложил 1 · без номера 1")

        async def spoil(*sources):
            broken.clear()
            broken.update(sources)
            # сводка общая для экранов и несколько секунд отдаётся без запроса
            await page.evaluate(f'import("/console/static/{STATIC_VERSION}/js/store.js").then(m => m.invalidate())')
            await office.locator("[data-vo-control=refresh]").click()

        await lead.click()
        await healthy()

        await spoil("queue/board")
        for number in numbers.values():
            await expect(number).to_have_text("неизвестно")
        await expect(release).not_to_contain_text("закрыто")
        await expect(people.filter(has_text="Собрать отчёт")).to_have_count(0)
        await expect(people.filter(has_text="Карточек нет")).to_have_count(0)
        await expect(office.locator(".vo-hall .vo-person:not([data-state=unknown])")).to_have_count(0)
        await expect(office.locator("[data-vo-station=queue] strong")).to_have_text("—")
        await expect(panel).to_contain_text("Неизвестно: доска")
        await spoil()
        await healthy()

        await spoil("agents/activity")
        await expect(office.locator(".vo-times")).to_contain_text(re.compile("Передачи: (нет данных|данные устарели)"))
        await expect(office.locator(".vo-feed li")).to_have_count(0)
        await expect(panel.locator("dt:text-is('Передачи за час') + dd")).to_have_text("неизвестно")
        await expect(office.get_by_text(re.compile("предлож|без номера|null|false|undefined"))).to_have_count(0)
        await spoil()
        await healthy()

        await spoil("overview")
        # Держателей подтверждает доска, остальные участники и их активность неизвестны.
        await expect(people).to_have_count(4)
        await expect(office.locator(".vo-hall > .vo-note")).to_contain_text("Сессии: ")
        await expect(office.locator(".vo-hall > .vo-note")).not_to_contain_text("никого нет")
        await expect(panel).to_contain_text("неизвестно")
        await expect(panel).not_to_contain_text(re.compile("не на связи|больше не"))
        await spoil()
        await healthy()

        await spoil("agents")
        await expect(people).to_have_count(11)
        await expect(office.locator(".vo-hall .vo-person[data-state=free]")).to_have_count(0)
        await expect(office.locator("[data-vo-station=dispatch]")).to_contain_text("неизвестно")
        await spoil()
        await healthy()

        if fault == "устарели":
            await page.evaluate("() => { const now = Date.now; Date.now = () => now() + 180_000; }")
        await spoil("inbox")
        await expect(entry.locator("strong")).to_have_text("—")
        await entry.click()
        await expect(panel).to_contain_text("Неизвестно: входящие")
        assert not errors
    finally:
        await page.context.close()


async def test_open_panel_follows_the_holder_when_the_registry_answers(served, chromium):
    routes, answered = _routes(), asyncio.Event()
    late = routes["**/console/api/overview*"]

    async def overview(route):
        if answered.is_set():
            await late(route)
        else:
            await route.fulfill(status=503, json={"detail": "Синтетический сбой"})

    routes["**/console/api/overview*"] = overview
    page, errors = await _open(chromium, served, 1280, {"inbox_error": False, "routes": routes})
    try:
        office = page.locator("#launcher .vo-office")
        await office.locator(".vo-hall .vo-person", has=page.locator("b", has_text="Claude-A")).click()
        panel = office.locator("#vo-dept-detail")
        await expect(panel.locator("dt:text-is('Связь') + dd")).to_have_text("неизвестно")
        answered.set()
        await office.locator("[data-vo-control=refresh]").click()
        await expect(panel.locator("dt:text-is('Связь') + dd")).to_contain_text("работает")
        await expect(panel).not_to_contain_text("больше не на связи")
        await expect(office.locator(".vo-hall .vo-person[aria-expanded=true]")).to_contain_text("Claude-A")
        assert not errors
    finally:
        await page.context.close()


async def test_first_load_is_a_calm_blank_and_stations_name_real_work(served, chromium):
    """До первого ответа нет ни «неизвестно», ни имён. После него участки называют свой последний след."""
    routes, gate = _routes(), asyncio.Event()

    def held(answer):
        async def handler(route):
            await gate.wait()
            await answer(route)
        return handler

    async def activity(route):
        lead = {"agent": "claude", "session": "Claude-A"}
        items = [{"id": f"event:{n}", "at": _iso(minutes=n), "kind": "progress", "label": "Отчёт о работе", "room": "main", "task_id": "T-1",
                  "title": "Собрать отчёт", "offer_id": None, "source": source, "target": None}
                 for n, source in enumerate((lead, {"agent": "claude", "session": "claude_technical_name"}), 1)]
        await route.fulfill(json={"generated_at": _iso(), "broker": [], "items": items, "handoffs": [], "stations": {
            "watch": {"at": _iso(minutes=6), "what": "напомнил координатору"},
            "check": {"at": _iso(hours=9), "what": "принял работу"}, "pm": {"at": _iso(minutes=12), "what": "дал поручение", **lead}}})

    async def money(route):
        await route.fulfill(json={"enabled": True, "available": True, "alive": True, "queue": 0, "model": "gemini-fixture",
                                  "last_daily_at": _iso(minutes=4)})

    routes["**/console/api/agents/activity"] = activity
    routes["**/console/api/finance/financier"] = money
    routes[re.compile(r"/console/api/inbox(?:\?|$)")] = lambda route: route.fulfill(
        json={"etag": "e", "items": [], "next": None, "clarifications": [], "counts": {"undecided": 0, "pending_undecided": 0, "waiting_decision": 0}, "owners": {}, "sources": [],
              "projects": [], "sla": {}})
    page, errors = await _open(chromium, served, 1280, {
        "inbox_error": False, "routes": {pattern: held(answer) for pattern, answer in routes.items()}})
    try:
        office = page.locator("#launcher .vo-office")
        await expect(office.locator(".vo-blank")).to_have_count(4)
        await expect(office.locator("[data-vo-station][data-state=loading]")).to_have_count(17)
        await expect(office.locator(".vo-group-title")).to_have_count(0)
        await expect(office).not_to_contain_text(re.compile("неизвестно|нет данных|без работы", re.I))
        gate.set()
        await expect(office.locator(".vo-blank")).to_have_count(0)
        watch, lead, finance = (office.locator(f"[data-vo-station={key}]") for key in ("watch", "pm", "finance"))
        # Проблемная карточка чужая: сторож за ней следит, сам он не заблокирован.
        await expect(watch).to_have_attribute("data-state", "free")
        await expect(watch).to_contain_text("напомнил координатору 6 мин назад")
        await expect(watch).to_contain_text("под присмотром проблемных: 1")
        await expect(watch.locator(".vo-tasks i")).to_have_count(0)
        await expect(office.locator("[data-vo-station=check]")).to_contain_text("принял работу 9 ч назад")
        # У свободного виден последний след, а не «неизвестно».
        await expect(office.locator(".vo-person", has_text="DOT").locator(".vo-person-doing")).to_contain_text("был на связи")
        # Заголовок группы не подменяет последний подтверждённый след участника.
        await expect(office.locator(".vo-current-state, .vo-person, [data-vo-station]").filter(
            has_text=re.compile("неизвестно", re.I),
        )).to_have_count(0)
        await expect(office.locator("[data-key=presence-unknown] h4")).to_contain_text("Состояние неизвестно")
        await expect(lead).to_contain_text("дал поручение 12 мин назад")
        await expect(lead).to_contain_text("Claude-A")
        await expect(finance).to_contain_text("проверил деньги 4 мин назад")
        await expect(finance.locator(".portrait")).to_have_attribute("data-portrait", "face-gemini")
        # Отчёт о ходе работы — не передача.
        await expect(office.locator(".vo-feed li")).to_have_count(0)
        assert not errors
    finally:
        gate.set()
        await page.context.close()


@pytest.mark.parametrize("kind, model, maker, width", [
    ("done", "gemini-fixture", "gemini", 1280),
    ("done", "unrecognized-fixture", "none", 1280),
    ("done", None, "none", 1280),
    ("done", None, "none", 390),
    ("error", "gemini-fixture", "none", 1280),
    (None, None, "none", 1280),
])
async def test_role_portraits_require_actual_receipts(served, chromium, kind, model, maker, width):
    async def agents(route):
        await route.fulfill(json={"accounts": [], "dispatcher": {"available": True, "alive": True,
                            "queue": 0, "last_result_at": _iso(minutes=10), "model": "opus-requested"}})

    async def overview(route):
        def role(key, served_model):
            return {"role": key, "model": served_model, "activity": [
                {"at": _iso(minutes=1), "kind": kind, "title": "Вызов модели"}]}
        activity = [role("secretary", model), role("translator", model)] if kind else []
        await route.fulfill(json={"executors": [], "registrations": [], "role_activity": activity})

    routes = {**_routes(count=0), "**/console/api/agents*": agents, "**/console/api/overview*": overview}
    page, errors = await _open(chromium, served, width, {"inbox_error": False, "routes": routes})
    try:
        office = page.locator("#launcher .vo-office")
        dispatch = office.locator("[data-vo-station=dispatch] .portrait")
        vera = office.locator("[data-vo-station=vera] .portrait")
        panel = office.locator("#vo-dept-detail")
        for name, portrait in (("dispatch", dispatch), ("vera", vera)):
            await office.locator(f"[data-vo-station={name}]").click()
            if kind:
                await expect(panel.locator(".vo-facts")).to_contain_text("Вызов модели")
            await expect(portrait).to_have_attribute("data-maker", maker)
            await expect(panel.locator(".portrait")).to_have_attribute("data-maker", maker)
            await page.keyboard.press("Escape")
        await expect(office.locator("[data-vo-station=watch] [data-bot=watch]")).to_have_count(1)
        assert not errors
    finally:
        await page.context.close()
