"""Паспорт диспетчера в окне «Агенты», проверка Chromium."""
from __future__ import annotations

import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium

BASE = {
    "name": "Server_Dispatcher", "mode": "live", "requested_mode": "live", "available": True, "alive": True,
    "host": "Vera 3 / vera3-dispatcher", "room_status": "ready", "pulse_at": "2026-12-20T03:19:58",
    "pulse_source": "dispatcher_runtime", "queue_name": "agent.office", "queue": 4, "model": "model-from-result",
    "model_at": "2026-12-20T03:19:57", "last_result_at": "2026-12-20T03:19:57", "window_h": 24,
    "target_s": 60, "total": 10, "within": 9, "share_pct": 90, "p50_s": 8, "p90_s": 40,
    "misses": {"timeout": 1}, "errors": [],
}


@pytest.mark.asyncio
async def test_owner_switch_reports_saved_mode_and_keeps_broker_available(served, chromium):
    context = await chromium.new_context(viewport={"width": 375, "height": 830})
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                               "url": served}])
    state = {**BASE, "owner_control_available": True}
    changes = []

    async def agents(route):
        await route.fulfill(json={"generated_at": "2026-12-20T03:20:00", "dispatcher": state,
                                 "counters": {"unassigned_cards": 0}, "accounts": []})

    async def change(route):
        assert route.request.method == "PUT"
        desired = route.request.post_data_json["mode"]
        changes.append(desired)
        state.update(requested_mode=desired, mode="legacy" if desired == "paused" else "live")
        await route.fulfill(json={"ok": True})

    await context.route(re.compile(r"/console/api/agents$"), agents)
    await context.route(re.compile(r"/console/api/agents/dispatcher-mode$"), change)
    page = await context.new_page()
    try:
        await page.goto(f"{served}/console/#agents-live")
        await page.locator('.am-node[data-role="secretary"]').click()
        await page.locator('[data-key="tool:dispatcher"] > summary').click()
        toggle = page.get_by_role("switch", name="Серверный режим")
        await expect(toggle).to_be_checked()
        await browser.shot(page, "agents-owner-control-live-375")
        await toggle.click()
        await expect(toggle).not_to_be_checked()
        await expect(page.locator(".ag-dispatcher summary").get_by_text("Прежний разбор", exact=True)).to_be_visible()
        resource = page.get_by_role("group", name="Ресурс диспетчера")
        await expect(resource.get_by_role("button", name=re.compile("^Брокер"))).to_be_visible()
        await browser.shot(page, "agents-owner-control-paused-375")
        await toggle.click()
        await expect(toggle).to_be_checked()
        assert changes == ["paused", "live"]
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_backlog_failure_is_visible_before_the_first_finished_pass(served, chromium):
    context = await chromium.new_context(viewport={"width": 375, "height": 830})
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                               "url": served}])
    await context.route(re.compile(r"/console/api/agents$"), lambda route: route.fulfill(json={
        "generated_at": "2026-12-20T03:20:00", "dispatcher": BASE, "counters": {"unassigned_cards": 0}, "accounts": []}))
    await context.route(re.compile(r"/console/api/finance/financier$"), lambda route: route.fulfill(json={
        "enabled": True, "available": True, "alive": True, "queue": 0, "open_suggestions": 0,
        "backlog": {"failed_at": "2026-12-20T03:19:58", "error_kind": "TimeoutError"}}))
    await context.route("**/console/api/agents/roles", lambda route: route.fulfill(json={"items": []}))
    page = await context.new_page()
    page.set_default_timeout(8000)
    try:
        await page.goto(f"{served}/console/#agents-live")
        await page.locator('[data-key="financier"] > summary').click()
        facts = page.locator('[data-key="financier"] .ag-facts')
        await expect(facts).to_contain_text("Сбой очереди")
        await expect(facts).to_contain_text("TimeoutError")
        await expect(facts).not_to_contain_text("undefined")
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_agent_presence_clock_expires_and_resets_on_fresh_pulse(served, chromium):
    context = await chromium.new_context(viewport={"width": 1280, "height": 800})
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                               "url": served}])
    agent = {"reference": "sol-test", "label": "Codex Sol", "model": "gpt-6.2-sol",
             "status": "instance_only", "alive": True, "active_until": "2026-12-20T03:20:06"}

    async def agents(route):
        await route.fulfill(json={"generated_at": "2026-12-20T03:20:00", "dispatcher": BASE,
                                  "pulse_interval_s": 30, "pulse_ttl_s": 180, "stale_after_s": 1800,
                                  "counters": {"unassigned_cards": 0}, "accounts": [{"sessions": [agent]}]})

    await context.route(re.compile(r"/console/api/agents$"), agents)
    page = await context.new_page()
    await page.clock.install()
    try:
        await page.goto(f"{served}/console/#agents-live")
        graph = page.get_by_role("region", name="Карта связей")
        await graph.get_by_role("button", name="Разработка", exact=True).press("Enter")
        node = graph.locator('.am-node[aria-label="Codex Sol"]')
        ring = node.locator(".am-pulse")
        await expect(ring).to_be_visible()
        await expect(ring).to_have_attribute("data-soon", "true")
        await node.press("Enter")
        detail = graph.locator(".am-pulse-detail")
        await expect(detail).to_contain_text("До потери связи: 0:")
        before = await detail.text_content()
        await page.clock.run_for(2000)
        await expect(detail).not_to_have_text(before)
        await page.clock.run_for(5000)
        await expect(node).to_have_count(0)
        await expect(graph.get_by_label("Участник карты").locator("option").filter(has_text="Codex Sol")).to_have_count(0)

        agent["active_until"] = "2026-12-20T03:52:00"
        agent["next_sync_at"] = "2026-12-20T03:50:00"
        await page.get_by_role("region", name="Агенты", exact=True).get_by_role(
            "button", name="Обновить раздел").click()
        await graph.get_by_role("button", name="Разработка", exact=True).press("Enter")
        await expect(ring).to_have_attribute("data-soon", "false")
        await node.press("Enter")
        await expect(detail).to_contain_text("До потери связи:")
        await expect(graph.locator(".am-worker")).to_contain_text("Плановый отчёт")
        await page.clock.fast_forward(20 * 60 * 1000)
        await expect(node).to_be_visible()
        await expect(detail).to_contain_text(re.compile(r"До потери связи: (11|12):"))
        await browser.shot(page, "agents-presence-1280")
    finally:
        await context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375, 1280])
async def test_dispatcher_passport_layout_and_truthful_liveness(served, chromium, width):
    context = await chromium.new_context(viewport={"width": width, "height": 800 if width == 1280 else 830}, reduced_motion="reduce")
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                               "url": served}])
    state = {**BASE, "model_served": "model-that-replied"}

    async def agents(route):
        await route.fulfill(json={"generated_at": "2026-12-20T03:20:00", "dispatcher": state,
                                 "counters": {"alive": 1, "busy": 1, "unassigned_cards": 0},
                                 "managed": [{"id": "sniffer", "name": "SnifferBot", "queue_name": "agent.sniffer"}],
                                 "accounts": [{
                                     "label": "Исполнительский аккаунт", "provider": "codex",
                                     "windows": [{"window": "5h", "percent_used": 27,
                                                  "resets_at": "2026-12-20T04:00:00"}],
                                     "sessions": [{"reference": "acer", "label": "Acer Office", "status": "busy",
                                                   "session_name": "acer-office-session",
                                                   "alive": True, "machine": "Acer", "runtime": "Windows",
                                                   "model": "codex-fixture", "subagents": 3, "cards_in_work": 1,
                                                   "stale": False, "reported_at": "2026-12-20T03:15:00",
                                                   "runtime_settings": {"client": "codex-desktop", "prompt": "local",
                                                                        "tools": "unavailable", "connectors": "unknown"}},
                                                  {"reference": "acer_alt", "label": "Acer Backup", "status": "ready",
                                                   "alive": True, "machine": "Acer", "runtime": "Windows",
                                                   "model": "backup-fixture", "cards_in_work": 0,
                                                   "stale": True, "reported_at": "2026-12-20T02:35:00"},
                                                  {"reference": "old", "label": "Архивная регистрация",
                                                   "status": "busy", "alive": False, "cards_in_work": 1}],
                                 }]})

    async def overview(route):
        shared = {"online": True, "confirmed": True, "state": "busy", "last_seen_at": "2026-12-20T03:19:55",
                   "assigned": [], "tasks": [], "done_7d": 0, "agent": "dot"}
        await route.fulfill(json={"generated_at": "2026-12-20T03:20:00", "flow": [], "registrations": [],
                                  "sla_days": [], "executors": [
            {**shared, "session": "Acer_Office", "registration_reference": "acer",
             "tasks": [{"room": "main", "task_id": "synthetic", "title": "Синтетическая проверка"}]},
            {**shared, "session": "Acer_Backup", "registration_reference": "acer_alt", "state": "online"},
            {**shared, "session": "Separate_Cloud", "state": "online", "registration_reference": "cloud"},
            {**shared, "session": "Old_binding", "state": "online", "registration_reference": "old"},
            {**shared, "session": "No_instance", "state": "online", "confirmed": False, "registration_reference": "former"},
            {**shared, "session": "Ambiguous", "state": "online", "registration_reference": "duplicate"},
            {**shared, "session": "Ambiguous_2", "state": "online", "registration_reference": "duplicate"},
            *[{**shared, "session": f"Former_{i}", "online": False, "state": "busy",
               "tasks": [{"room": "main", "task_id": "stale", "title": "Старая задача"}]} for i in range(180)],
        ]})

    async def queue(route):
        await route.fulfill(json=[{"name": "agent.office", "active_version": 2, "versions": [
            {"version": 1, "steps": [{"provider": "inactive-provider"}]},
            {"version": 2, "steps": [{"provider": "codex", "model": "configured-primary"},
                                     {"provider": "gemini", "model": "configured-fallback", "tier": "free"}]},
        ]}])

    async def financier(route):
        await route.fulfill(json={"enabled": True, "available": True, "alive": True, "model": "finance-fixture",
                                  "queue": 3, "open_suggestions": 2, "last_daily_at": "2026-12-20T03:19:57",
                                  "backlog": {"at": "2026-12-20T03:19:58", "total": 83, "done": 4, "unknown": 74, "left": 5,
                                              "reasons": {"new": 3, "rules": 2}, "result": {"no_data": 74},
                                              "rules_version": "0a1b2c3d",
                                              "events": {"total": 42, "done": 0, "waiting_owner": 42, "left": 0}}})

    vera = {"agent": "vera", "session": None}
    dispatcher = {"agent": "dispatcher", "session": None}
    acer = {"agent": "dot", "session": "Acer_Office"}
    backup = {"agent": "dot", "session": None, "reference": "acer_alt"}
    sender = {"agent": "outside", "session": "External_Cloud"}
    items = [
            {"id": "5", "at": "2026-12-20T03:20:00", "kind": "request", "label": "Запрос Веры",
             "room": "main", "task_id": "T-held", "title": "Поручение диспетчеру",
             "source": vera, "target": dispatcher},
            {"id": "4", "at": "2026-12-20T03:19:59", "kind": "assign", "label": "Отдельная сессия Acer",
             "room": "main", "task_id": "T-held", "title": "Карточка резервного исполнителя",
             "source": dispatcher, "target": backup},
            {"id": "3", "at": "2026-12-20T03:19:58", "kind": "assign", "label": "Задача назначена",
             "room": "main", "task_id": "T-held", "title": "Реальная передача в тесте",
             "source": dispatcher, "target": acer},
            {"id": "2", "at": "2026-12-20T03:19:57", "kind": "report", "label": "Ответ диспетчеру",
             "room": "main", "task_id": "T-held", "title": "Обратная связь",
             "source": acer, "target": dispatcher},
            {"id": "1", "at": "2026-12-20T03:19:53", "kind": "progress", "label": "Сообщён прогресс",
             "room": "main", "task_id": "T-held", "title": "Без получателя",
             "source": sender, "target": None},
            *[{"id": f"seen-{i}", "at": "2026-12-20T03:18:53", "kind": "progress", "label": f"Событие {i}",
               "room": "main", "task_id": "T-held", "title": "Активность",
               "source": {"agent": "others", "session": f"Seen_{i}"}, "target": None} for i in range(7)],
            {"id": "rare", "at": "2026-12-20T03:10:53", "kind": "offer", "label": "Редкая связь",
             "room": "main", "task_id": "T-held", "title": "Передача на удалённой сессии",
             "source": {"agent": "other", "session": "Rare_Cloud"},
             "target": {"agent": "outside", "session": "Rare_Partner"}},
        ]

    async def activity(route):
        await route.fulfill(json={"generated_at": "2026-12-20T03:20:00", "items": items})

    async def sniffer_chain(route):
        await route.fulfill(json={"name": "agent.sniffer", "status": "configured", "active": True,
                                  "last_served_model": "observed-sniffer-model", "jobs_24h": 3})

    await context.route(re.compile(r"/console/api/agents$"), agents)
    await context.route(re.compile(r"/console/api/agents/activity$"), activity)
    # Legacy registries still expose independent service nodes during rolling deployments.
    await context.route("**/console/api/agents/roles", lambda route: route.fulfill(json={"items": []}))
    await context.route(re.compile(r"/console/api/overview$"), overview)
    await context.route(re.compile(r"/console/api/studio/broker/queues$"), queue)
    departments = ["Входящие", "Медиа", "Сессии", "Память и поиск", "Автоматизация", "Аналитика",
                   "Подключения", "Планирование", "Документы"] if width == 1280 else []
    await context.route("**/console/api/studio/team", lambda route: route.fulfill(json={
        "agents": [{"agent_def_id": "engineer", "name": "Инженер Веры", "version": 1, "active": True,
                    "policy": {"department": "Разработка", "role": "Разработчик"}},
                   *[{"agent_def_id": f"fixture-{i}", "name": f"Участник {i}", "version": 1,
                      "active": True, "policy": {"department": name}} for i, name in enumerate(departments)]],
        "plans": [], "runs": [], "scheduler_enabled": False,
    }))
    await context.route("**/console/api/inbox/rules", lambda route: route.fulfill(json={"text": "Общие правила"}))
    await context.route("**/console/api/agents/prompts", lambda route: route.fulfill(json={
        "items": [
            {"id": "sniffer", "project": "sniffer", "name": "SnifferBot", "version": 0,
             "workflow": "sniffer", "prompt": "Найти источники"},
            {"id": "pm", "project": "vera", "name": "PM", "version": 2,
             "workflow": "pm", "prompt": "Подготовить задание"},
        ], "unavailable": [],
    }))
    await context.route(re.compile(r"/console/api/finance/financier$"), financier)
    await context.route(re.compile(r"/console/api/sniffer/chain$"), sniffer_chain)
    await context.route(re.compile(r"/console/api/sniffer/session$"),
                        lambda route: route.fulfill(json={"sessions": [], "can_reauth": True}))
    page = await context.new_page()
    await page.clock.install()
    page.set_default_timeout(8000)
    try:
        entry = "team" if width == 1280 else "agents-live"
        await page.goto(f"{served}/console/#{entry}")
        window = page.locator(".win[data-win='team']")
        view = window.locator("[data-view='agents-live']")
        card = view.locator(".ag-dispatcher")
        route_map = view.get_by_role("region", name="Маршрут входящих")
        graph = view.get_by_role("region", name="Карта связей")
        await expect(graph.locator(".am-lines > path").first).to_be_attached()
        await expect(graph.locator(".am-history li")).to_have_count(len(items))
        center = graph.locator('.am-node[data-kind="coordinator"]')
        await expect(center).to_have_attribute("aria-label", "Вера")
        await expect(center).to_have_css("--map-x", "50%")
        assert await center.evaluate("(node) => node.style.getPropertyValue('--map-y')") == "50%"
        dispatcher_node = graph.locator('.am-node[data-kind="dispatcher"]')
        assert await dispatcher_node.evaluate("(node) => node.style.getPropertyValue('--map-y')") != "50%"
        await expect(graph.locator('[data-kind="service"][aria-label="SnifferBot"]')).to_be_visible()
        for group_name in ("Разработка", "ОТК"):
            await expect(graph.locator(f"[data-kind=group][aria-label='{group_name}']")).to_be_visible()
        for name in ("Вера", "Диспетчер", "Разработка", "ОТК", "SnifferBot"):
            label = graph.get_by_role("button", name=name, exact=True).locator(".am-node-label")
            assert await label.evaluate("""el =>
                el.scrollWidth <= el.clientWidth && getComputedStyle(el).textOverflow !== 'ellipsis'
            """), name
        assert await graph.locator(".am-stage").evaluate("""stage => {
            const labels = [...stage.querySelectorAll('.am-node-label')].map(el => el.getBoundingClientRect());
            return labels.every((a, i) => labels.slice(i + 1).every(b =>
                a.right <= b.left + 1 || b.right <= a.left + 1 || a.bottom <= b.top + 1 || b.bottom <= a.top + 1));
        }""")
        for edge in await graph.locator(".am-lines > path").evaluate_all("paths => paths.map(p => p.dataset.key)"):
            assert "sniffer" not in edge  # no event named this service
        clipped_nodes = await graph.locator(".am-stage").evaluate("""stage => {
            const rect = stage.getBoundingClientRect();
            return [...stage.querySelectorAll('.am-node')].filter(node => {
                const b = node.getBoundingClientRect();
                return b.left < rect.left - 1 || b.right > rect.right + 1
                    || b.top < rect.top - 1 || b.bottom > rect.bottom + 1;
            }).map(node => ({ name: node.title, position: node.getBoundingClientRect().toJSON(), stage: rect.toJSON() }));
        }""")
        assert not clipped_nodes
        if width == 1280:
            await expect(graph.locator(".am-node")).to_have_count(16)
            assert await graph.locator(".am-scroll").evaluate("""scroller => {
              const box = scroller.getBoundingClientRect();
              return box.bottom <= innerHeight && scroller.scrollHeight <= scroller.clientHeight + 1 &&
                [...scroller.querySelectorAll('.am-node')].every(n => {
                  const r = n.getBoundingClientRect();
                  return r.top >= box.top && r.bottom <= box.bottom;
                });
            }""")
        await browser.shot(page, f"agents-coordination-{width}")
        await center.press("Enter")
        await expect(graph.locator(".am-lines > path[data-selected=true]")).to_have_count(1)
        await expect(graph.locator(".am-history li")).to_have_count(1)
        await expect(graph.get_by_text("Запрос Веры")).to_be_visible()
        selected = graph.get_by_role("region", name="Выбранный участник")
        await expect(selected.get_by_role("button", name="Входящие Офиса")).to_be_visible()
        if width < 700:
            await selected.get_by_role("button", name="К карте").click()
        else:
            await center.press("Enter")
        await graph.get_by_role("button", name="Разработка", exact=True).press("Enter")
        await expect(selected.get_by_role("list", name="Профили группы")).to_contain_text("Инженер Веры")
        team = selected.get_by_role("list", name="Исполнители на связи")
        await expect(team.locator(":scope > li")).to_have_count(3)
        await expect(graph.locator(".am-node[data-kind=actor]")).to_have_count(3)
        for obsolete in ("Former_", "Архивная регистрация", "Старая задача", "No_instance", "Old_binding", "Ambiguous"):
            await expect(graph).not_to_contain_text(obsolete)
        await expect(team).to_contain_text("codex-fixture")
        await expect(team).to_contain_text("Windows · Acer")
        await expect(team).to_contain_text("Синтетическая проверка")
        await expect(team).to_contain_text("осталось 73%")
        await browser.shot(page, f"agents-team-panel-{width}")
        await graph.get_by_label("Участник карты").select_option(value='["group","ОТК"]')
        await expect(selected).to_contain_text("Нет подтверждённых профилей")
        picker = graph.get_by_label("Участник карты")
        await picker.select_option(label="SnifferBot")
        await expect(selected).to_contain_text("agent.sniffer")
        await expect(selected).to_contain_text("observed-sniffer-model")
        panel = graph.locator(".am-panel")
        field = panel.locator('[data-key="prompt:sniffer:sniffer"]').get_by_label("Промпт агента")
        await expect(field).to_be_visible()
        await field.fill("Черновик поиска")
        await picker.select_option(value='["service","vera:pm"]')
        pm = panel.locator('[data-key="prompt:vera:pm"]')
        await expect(pm).to_have_count(1)
        await expect(pm.get_by_label("Промпт агента")).to_have_value("Подготовить задание")
        assert await panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1 && el.scrollTop === 0")
        await browser.shot(page, f"agents-pm-panel-{width}")
        await picker.select_option(label="SnifferBot")
        await expect(field).to_have_value("Черновик поиска")
        await field.focus()
        state.update(queue=9)
        async with page.expect_response("**/api/agents"):
            await page.clock.fast_forward(16000)
        await expect(field).to_be_focused()
        await expect(field).to_have_value("Черновик поиска")
        await expect(page).to_have_url(re.compile("#agents-live$"))
        await picker.select_option(label="Диспетчер")
        selected = graph.get_by_role("region", name="Выбранный участник")
        await expect(selected).to_contain_text("model-that-replied · запрошена model-from-result")
        await panel.get_by_role("button", name="Правила диспетчера", exact=True).click()
        if await view.locator("[data-dispatcher-prompt]").count():
            prompt = window.locator("dialog.inspector")
            await expect(prompt.get_by_role("heading", name="Правила диспетчера")).to_be_visible()
            await expect(prompt.get_by_role("textbox", name="Правила диспетчера")).to_have_value("Общие правила")
            await prompt.get_by_role("button", name="Закрыть карточку").click()
            await expect(prompt).to_be_hidden()
        else:
            rules = view.locator(".ag-rules details")
            await expect(rules).to_have_attribute("open", "")
            await expect(rules.get_by_role("textbox", name="Правила диспетчера")).to_have_value("Общие правила")
            await rules.locator("summary").click()
            await expect(rules).not_to_have_attribute("open", "")
        await picker.select_option(value='["registration","acer",null]')
        mapped_acer = graph.locator('.am-node[aria-label="Acer Office"]')
        await expect(panel.locator(".ag-session:visible")).to_have_count(1)
        await expect(panel.locator(".ag-window:visible")).to_contain_text("Осталось 73%")
        identity = panel.locator(".ag-session:visible")
        await expect(identity.locator('dt:text-is("Сессия") + dd')).to_have_text("acer-office-session")
        await expect(identity.locator('dt:text-is("Модель или версия клиента") + dd')).to_have_text("codex-fixture")
        await expect(identity.locator('dt:text-is("Машина") + dd')).to_have_text("Acer")
        await expect(identity.locator('dt:text-is("Среда") + dd')).to_have_text("Windows")
        await expect(identity.get_by_text("Самоотчёт · Codex Desktop")).to_be_visible()
        await expect(identity.locator('dt:text-is("Промпт") + dd')).to_have_text("Настраивается в клиенте")
        await expect(identity.locator('dt:text-is("Инструменты") + dd')).to_have_text("Недоступно в клиенте")
        await expect(identity.locator('dt:text-is("Коннекторы") + dd')).to_have_text("Не сообщено")
        await expect(identity.get_by_text("Редактирование настроек внешнего клиента здесь недоступно", exact=False)).to_be_visible()
        await expect(mapped_acer).to_have_attribute("aria-pressed", "true")
        await expect(panel.locator(".ag-session:visible")).to_contain_text("Синтетическая проверка")
        await expect(graph.get_by_role("region", name="Выбранный участник")).to_contain_text("codex-fixture")
        await expect(graph.locator(".am-history li")).to_have_count(2)
        await expect(graph.get_by_text("Без получателя")).not_to_be_visible()
        if width == 1280:
            await page.set_viewport_size({"width": 768, "height": 830})
            await expect(mapped_acer).to_have_attribute("aria-pressed", "true")
            assert await graph.evaluate("el => el.scrollWidth <= el.clientWidth")
            await page.set_viewport_size({"width": 1280, "height": 830})
        await graph.get_by_label("Участник карты").select_option(value="")
        for historical in ("External_Cloud", "Rare_Cloud", "Rare_Partner", "Seen_"):
            await expect(graph.locator("option").filter(has_text=historical)).to_have_count(0)
        await expect(graph.locator(".am-history")).to_contain_text("External_Cloud")
        await expect(graph.locator(".am-history")).to_contain_text("Rare_Partner")
        await graph.get_by_label("Участник карты").select_option(value='["registration","acer_alt",null]')
        await expect(graph.locator(".am-history li")).to_have_count(1)
        await expect(graph.get_by_role("region", name="Выбранный участник")).to_contain_text("backup-fixture")
        await browser.shot(page, f"agents-selected-{width}")
        items.insert(0, {"id": "new", "at": "2026-12-20T03:20:00", "kind": "progress", "label": "Новое событие",
                         "room": "main", "task_id": "T-held", "title": "Живое обновление",
                         "source": backup, "target": None})
        await page.clock.fast_forward(16000)
        await expect(graph.get_by_label("Участник карты")).to_have_value('["registration","acer_alt",null]')
        await expect(graph.locator(".am-history li")).to_have_count(2)
        await expect(graph.get_by_text("Живое обновление")).to_be_visible()
        await graph.get_by_label("Участник карты").select_option(value="")
        await expect(view.locator(".ag-counters")).to_contain_text("3 на связи")
        await expect(route_map.get_by_role("button", name=re.compile("^Входящие"))).to_be_visible()
        await expect(route_map.locator(".ag-dispatch").get_by_role("button", name=re.compile("^Брокер"))).to_be_visible()
        await expect(route_map.locator(":scope > :last-child")).to_have_attribute("aria-label", "Исполнители")
        finance_card = route_map.locator('[data-key="financier"]')
        await expect(finance_card.get_by_text("Финансист", exact=True)).to_be_visible()
        await finance_card.locator(":scope > summary").click()
        await expect(finance_card.get_by_text("finance-fixture", exact=True)).to_be_visible()
        for fact in ("4 из 83", "74", "5 · ещё не разбирались: 3, сменились правила: 2", "0a1b2c3d"):
            await expect(finance_card.get_by_text(fact, exact=True)).to_be_visible()
        await expect(finance_card.get_by_text("нет данных для вывода: 74", exact=False)).to_be_visible()
        await expect(finance_card.get_by_role("button", name="Открыть Финансы")).to_be_visible()
        await finance_card.locator(":scope > summary").click()
        assert not await page.locator("[data-section=department], [data-section=duties]").count()
        await expect(card.get_by_text("Server_Dispatcher")).to_be_visible()
        await expect(card.get_by_text("Запись карточки подтверждена")).not_to_be_visible()
        await browser.shot(page, f"agents-flow-{width}")
        await card.locator("summary").click()
        await expect(card.get_by_text("Запись карточки подтверждена")).to_be_visible()
        await expect(card.get_by_text("90% за 60 с (9 из 10)")).to_be_visible()
        await expect(card.get_by_text("Модель ответа", exact=True)).to_be_visible()
        await expect(card.get_by_text("model-that-replied", exact=False)).to_be_visible()
        await expect(card.get_by_text("model-that-replied", exact=False)).to_contain_text("запрошена model-from-result")
        await expect(card.get_by_text("codex · configured-primary")).to_be_visible()
        await expect(card.get_by_text("gemini · configured-fallback · free")).to_be_visible()
        assert await card.get_by_text("inactive-provider").count() == 0
        acer = route_map.locator('[data-key="acer"]')
        assert await acer.count() == 1
        group = route_map.locator('.ag-group:has([data-key="acer"])')
        await expect(group.locator(".ag-session")).to_have_count(2)
        await expect(group.locator("progress")).to_have_count(1)
        await expect(group.locator(".ag-window")).to_contain_text("использовано 27% · сброс")
        await expect(acer.locator(".ag-report")).to_have_text("Отчёт · 5 мин назад")
        await expect(group.locator(".ag-report.muted")).to_have_text("Устаревший отчёт · 45 мин назад")
        await expect(route_map.get_by_text("Separate_Cloud (Dot)", exact=True)).to_be_visible()
        await acer.locator("summary").click()
        await expect(acer.locator('dt:has-text("Субагенты") + dd')).to_have_text("3")
        await expect(acer.get_by_text("codex-fixture", exact=True)).to_be_visible()
        await expect(acer.get_by_text("Исполнительский аккаунт", exact=False)).to_be_visible()
        await expect(acer.get_by_role("button", name="Синтетическая проверка")).to_be_visible()
        assert await page.locator(".win[data-win='team']").count() == 1
        assert await view.evaluate("el => el.scrollWidth <= el.clientWidth")
        state.update(alive=False, room_status=None, model_served=None)
        await page.reload()
        await expect(card.get_by_text("Пульс не подтверждён", exact=False)).to_be_visible()
        assert await card.get_by_text("Запись карточки подтверждена").count() == 0
        state.update(runtime_error="queue_inactive")
        await page.reload()
        await card.locator("summary").click()
        await expect(card.get_by_text("У очереди нет активной версии")).to_be_visible()
        await expect(card.get_by_text("Запрошенная модель", exact=True)).to_be_visible()
        await expect(card.get_by_text("model-from-result")).to_contain_text("провайдер не подтвердил модель ответа")
        assert await card.get_by_text("Модель ответа", exact=True).count() == 0
        assert await card.evaluate("el => el.scrollWidth <= el.clientWidth")
        await browser.shot(page, f"agents-model-unconfirmed-{width}")
        state.update(model="gemini/gemini-2.5-flash", model_served="gemini-3.5-flash-lite")
        await page.reload()
        await card.locator("summary").click()
        answer = card.get_by_text("gemini-3.5-flash-lite", exact=False)
        await expect(answer).to_contain_text("запрошена gemini/gemini-2.5-flash")
        state.update(model="vendor-a/generic", model_served="vendor-b/generic")
        await page.reload()
        await card.locator("summary").click()
        await expect(card.get_by_text("vendor-b/generic")).to_contain_text("запрошена vendor-a/generic")
        state.update(model="vendor-a/generic", model_served="generic")
        await page.reload()
        await card.locator("summary").click()
        assert "запрошена" not in await card.inner_text()
        assert await card.evaluate("el => el.scrollWidth <= el.clientWidth")
        connected = view.get_by_role("region", name="Подключённые агенты")
        sniffer = connected.get_by_role("button", name=re.compile(r"SnifferBot.*agent\.sniffer.*observed-sniffer-model"))
        await expect(sniffer).to_be_visible()
        await expect(view.locator(".ag-counters")).to_contain_text("3 на связи")
        await sniffer.click()
        await expect(page).to_have_url(re.compile("#agents-live$"))
        inline = connected.locator('[data-key="managed:sniffer"]')
        await expect(inline.get_by_text("Сессия Telegram", exact=True)).to_be_visible()
        await inline.get_by_text("Настроить цепочку", exact=True).click()
        await expect(inline.get_by_text("Цепочка Сниффер · agent.sniffer недоступна", exact=True)).to_be_visible()
        assert not await inline.get_by_text("agent.office", exact=True).count()
        assert not await inline.locator(".bq-save").count()
        await expect(page).to_have_url(re.compile("#agents-live$"))
        await graph.locator(".am-history").get_by_role("button", name=re.compile("Реальная передача")).click()
        await page.wait_for_url("**/#task:main:T-held")
    finally:
        await context.close()


@pytest.mark.asyncio
async def test_same_display_name_and_ambiguous_actor_do_not_collapse_edges(served, chromium):
    page, _ = await browser.open_console(chromium, served, 1280)
    edges = await page.evaluate("""async () => {
        const {agentMap} = await import('./static/js/views/agents-map.js');
        const officeActor = {agent:'codex',session:'Shared'};
        const first = {reference:'r1',registration:'r1',label:'Одинаковое имя',actor:officeActor,alive:true};
        const second = {...first,reference:'r2',registration:'r2'};
        const event = {id:'1',label:'Событие',at:'2026-12-20T03:18:53',
            source:officeActor,target:{...officeActor,reference:'r2'}};
        const map = agentMap({dispatcher:{},activity:{items:[event]}}, [first,second],
            JSON.stringify(["group","Разработка"]), () => {}, () => {}, () => {});
        return [...map.querySelectorAll('.am-lines > path')].map(path => JSON.parse(path.dataset.key).map(key => JSON.parse(key)));
    }""")
    # A non-unique old address must neither create a third member nor map to one of the two.
    assert edges == []


@pytest.mark.asyncio
async def test_agent_settings_stay_on_the_map_and_only_load_the_bound_queue(served, chromium):
    context = await chromium.new_context(viewport={"width": 375, "height": 830})
    await context.add_cookies([{"name": browser.session.CONSOLE_COOKIE, "value": browser.console_token(),
                                "url": served}])
    changes = []
    fixtures = {
        "agents": {"generated_at": "2026-12-20T03:20:00", "dispatcher": BASE, "accounts": [],
                   "counters": {"unassigned_cards": 0},
                   "managed": [{"id": "finance", "name": "Финансист", "queue_name": "agent.office",
                                "hub_name": "finance-owner", "enabled": True}]},
        "vera/hub/admin": {"agents": [{"id": 7, "name": "finance-owner", "enabled": True, "allow": ["vera"]},
                                      {"id": 8, "name": "external-agent", "enabled": True, "allow": ["aib"]}]},
        "studio/team": {"agents": [{"agent_def_id": "report", "name": "Автор отчётов", "version": 1,
                                    "model": "model-example", "active": True}],
                        "plans": [], "runs": [], "scheduler_enabled": False},
        "studio/models": [],
        "studio/broker/queues": [{"name": name, "kind": "agent", "active_version": 1,
                                  "versions": [{"version": 1, "capability": "chat:smart", "steps": [],
                                                "deadline_ms": 20000}]} for name in ["agent.other", "agent.office"]],
        "studio/broker/queues/agent.office/stats": {"jobs": 0, "spend_usd": 0, "answered": []},
    }

    async def respond(route):
        if route.request.method != "GET":
            changes.append(route.request.method)
        await route.fulfill(json=fixtures[route.request.url.split("/api/")[1]])

    for path in fixtures:
        await context.route("**/console/api/" + path, respond)
    await context.route("**/console/api/agents/roles", lambda route: route.fulfill(json={"items": []}))
    page = await context.new_page()
    try:
        await page.goto(f"{served}/console/#agents-live")
        connected = page.get_by_role("region", name="Подключённые агенты")
        await connected.get_by_text("Финансист", exact=True).click()
        card = connected.locator('[data-key="managed:finance"]')
        await expect(connected.locator('[data-key="hub:7"]')).to_have_count(0)
        await card.get_by_text("Права и подключение", exact=True).click()
        await expect(page.get_by_text("Агент finance-owner", exact=True)).to_be_visible()
        await page.get_by_role("button", name="Отмена", exact=True).click()
        await card.get_by_text("Настроить цепочку", exact=True).click()
        await expect(card.get_by_text("Общая цепочка диспетчера", exact=False)).to_be_visible()
        await expect(card.locator(".bq-save")).to_be_visible()
        assert not await card.locator(".bq-new, .bq-row").count()
        assert not await card.get_by_text("agent.other", exact=True).count()
        await connected.get_by_text("external-agent", exact=True).click()
        await expect(connected.locator('[data-key="hub:8"]').get_by_text("Новый токен")).to_be_visible()
        await connected.get_by_text("Автор отчётов", exact=True).click()
        await connected.get_by_text("Изменить агента", exact=True).click()
        await expect(page.get_by_label("Имя", exact=True)).to_have_value("Автор отчётов")
        await expect(page).to_have_url(re.compile("#agents-live$"))
        assert not changes
    finally:
        await context.close()
