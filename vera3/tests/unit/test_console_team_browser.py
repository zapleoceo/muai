"""Единый список агентов, схема связей и паспорта в настоящем браузере."""
import re

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from playwright.async_api import expect
from test_console_browser import (
    ATLAS,
    STUDIO,
    WIDTHS,
    open_console,
    open_directory,
    shot,
    window,
)
from test_console_dispatcher_passport_browser import BASE
from vera_shared.room import messages, tasks

served = browser.served
chromium = browser.chromium


async def fits(page) -> bool:
    """Neither the page nor the panel may scroll sideways."""
    return await page.evaluate("""() => [document.documentElement,
        ...document.querySelectorAll('.am-panel, .ag-directory, .ag-settings, .ag-screen, .inspector[open]')]
        .every(e => e.scrollWidth <= e.clientWidth + 2)""")


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_registry_without_activity(served, chromium, monkeypatch, width):
    from vera_shared.office.registry import enrollment
    from vera_shared.room.lease_instances import register_instance

    monkeypatch.setitem(WIDTHS, width, 840)
    for label in ("North", "South"):
        issued = await register_instance(principal="fixture", label=label, session=label)
        await enrollment.office_hello("fixture", issued["instance"], enrollment.HelloClaim(
            "test", "desktop", "fixture", ("Sample",), registration_version=2))
    await enrollment.office_state("fixture", issued["instance"], "offline", "low", None)
    page, problems = await open_console(chromium, served, width, "#people")
    directory = await open_directory(page)
    panel = window(page, "team").locator(".am-panel")
    rows = directory.locator(".ag-found")
    await directory.get_by_label("Команда или отдел").select_option("registry")
    await expect(rows).to_have_count(2)
    await directory.scroll_into_view_if_needed()
    await shot(page, f"{width}-registry")
    await directory.get_by_label("Статус участника").select_option("offline")
    await expect(rows).to_have_count(1)
    assert await fits(page)
    await rows.click()
    await expect(panel.get_by_role("heading", name="Fixture, desktop")).to_be_visible()
    copy = await panel.inner_text()
    for expected in ("Не на связи", "Самоотчёт сессии", "По отчёту на исходе", "Нет данных", "Sample",
                     "Нет подтверждения", "меняются в её клиенте"):
        assert expected in copy
    assert issued["instance_id"] not in copy and issued["instance"] not in copy
    assert not await panel.locator("textarea, input").count()
    assert await fits(page)
    await shot(page, f"{width}-registration")

    await panel.get_by_role("button", name="Освободить имя сессии").click()
    dialog = window(page, "team").locator(".inspector")
    await expect(dialog.get_by_text("потеряет текущий вход", exact=False)).to_be_visible()
    await shot(page, f"{width}-free-name")
    async with page.expect_response("**/api/registrations/free-session") as freed:
        await dialog.get_by_role("button", name="Освободить имя", exact=True).click()
    assert (await (await freed.value).json())["session"] == "South"
    await expect(dialog).to_be_hidden()
    await expect(directory).to_be_visible()
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_connected_agent_keeps_registration_in_its_panel(served, chromium, monkeypatch, width):
    """The panel holds the registration of a live agent and of the same agent after it goes offline."""
    from datetime import UTC, datetime

    monkeypatch.setitem(WIDTHS, width, 840)
    at = datetime.now(UTC).isoformat()
    task = {"room": "main", "task_id": "T1", "title": "Проверка отчёта"}
    registration = {
        "reference": "acer", "label": "Acer_Office", "session_name": "Acer_Office", "principal": "claude",
        "account": "claude", "runtime": "Windows", "machine": "Acer", "alive": True, "presence": "working", "status": "ready",
        "status_source": "probe", "last_seen_at": at, "ready_until": at, "configured_model": "claude-opus-5-6",
        "claimed_projects": ["muai", "sim"], "verified_projects": ["muai"], "quota_report": "ok",
        "passport": {"account_label": "team@example.test", "account_provider": "anthropic", "plan": "Max",
                     "hardware": {"name": "Acer", "ram_gb": "32"}, "limits_measured_at": at,
                     "limits": [{"window": "5h", "percent_used": 27}]}}
    member = {"reference": "acer", "label": "Acer_Office", "session_name": "Acer_Office", "alive": True, "presence": "working",
              "status": "ready", "stale": False, "reported_at": at, "machine": "Acer", "runtime": "Windows",
              "model": "claude-opus-5-6", "cards_in_work": 1, "passport_missing": []}
    agents = {"generated_at": at, "dispatcher": BASE, "counters": {"unassigned_cards": 0}, "accounts": [
        {"key": "a", "label": "team@example.test", "provider": "anthropic", "sessions": [member],
         "windows": [{"window": "5h", "percent_used": 27}]}]}
    overview = {"generated_at": at, "flow": [], "sla_days": [], "registrations": [registration], "executors": [
        {"registration_reference": "acer", "agent": "claude", "session": "Acer_Office", "online": True,
         "confirmed": True, "state": "busy", "last_seen_at": at, "tasks": [task], "done_7d": 4,
         "assigned": [{**task, "task_id": "T2", "title": "Сверка плана"}]}]}
    page, problems = await open_console(chromium, served, width)
    page.set_default_timeout(6000)
    await page.route(re.compile(r"/api/agents$"), lambda route: route.fulfill(json=agents))
    await page.route(re.compile(r"/api/overview(?:[?]|$)"), lambda route: route.fulfill(json=overview))
    await page.route("**/api/names", lambda route: route.fulfill(json={"claude/acer_office": "Acer_Office"}))
    await page.reload()
    directory = await open_directory(page, "Сверка плана")
    await directory.locator(".ag-found").click()
    panel = window(page, "team").locator(".am-panel")
    await expect(page.locator('.ag-found[aria-pressed="true"]')).to_have_attribute("aria-label", "Acer_Office")
    for name in ("Проверка отчёта · В работе", "Сверка плана · Назначена"):
        await expect(panel.get_by_role("button", name=name)).to_be_visible()
    await expect(panel.get_by_text("Закрыто за 7 дней · 4")).to_be_visible()
    await expect(panel.get_by_role("button", name="Освободить имя сессии")).to_be_hidden()
    details = panel.locator(".ag-registration")
    await details.locator("summary").click()
    for caption, value in (("Доступ подтверждён", "muai"), ("Заявлены сессией", "muai, sim"), ("Тариф", "Max"),
                           ("Железо", "Acer · 32 ГБ"), ("Подтверждённая учётка", "claude")):
        await expect(details.locator(f'dt:text-is("{caption}") + dd')).to_have_text(value)
    await expect(panel.get_by_role("button", name="Освободить имя сессии")).to_be_visible()
    await details.scroll_into_view_if_needed()
    assert await fits(page)
    await shot(page, f"{width}-connected-agent")

    agents["accounts"] = []
    overview["executors"] = []
    registration.update(alive=False, presence="offline", status="offline", status_source="report")
    await page.reload()
    directory = await open_directory(page, "acer")
    await directory.locator(".ag-found").click()
    await expect(panel.get_by_role("heading", name="Acer_Office")).to_be_visible()
    await expect(panel.get_by_text("Не на связи").first).to_be_visible()
    await expect(panel.locator('dt:text-is("Доступ подтверждён") + dd')).to_have_text("muai")
    await panel.get_by_role("button", name="К списку", exact=True).click()
    await expect(directory.get_by_role("searchbox")).to_have_value("acer")
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
async def test_archived_registrations_stay_findable(served, chromium):
    page, problems = await open_console(chromium, served, 1280)
    old = {"reference": "old", "label": "Давний", "principal": "claude", "account": None, "runtime": "CLI",
           "machine": "Asus", "status": "offline", "status_source": "report", "last_seen_at": "2026-11-01T10:00:00",
           "claimed_projects": [], "verified_projects": [], "quota_report": None}
    await page.route(re.compile(r"/api/overview(?:[?]|$)"), lambda route: route.fulfill(json={
        "generated_at": "2026-12-16T10:00:00", "flow": [], "sla_days": [], "executors": [], "registrations": [old]}))
    await page.reload()
    directory = await open_directory(page, "давний")
    await expect(directory.get_by_text("Скрыто в архиве · 1")).to_be_visible()
    await expect(directory.locator(".ag-found")).to_have_count(0)
    await directory.get_by_role("checkbox").check()
    await directory.locator(".ag-found").click()
    await expect(window(page, "team").locator(".am-panel").get_by_role("heading", name="Давний")).to_be_visible()
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
@pytest.mark.parametrize("fragment", ["#people", "#executors"])
async def test_old_links_open_the_directory(served, chromium, monkeypatch, width, fragment):
    monkeypatch.setitem(WIDTHS, width, 840)
    page, problems = await open_console(chromium, served, width, fragment)
    team = window(page, "team")
    await team.locator(".ag-directory").wait_for()
    await expect(team.locator(".ag-directory .ag-found[data-kind=coordinator]")).to_be_visible()
    await expect(team.locator(".ag-directory [data-role=developer] .portrait img")).to_be_visible()
    await page.wait_for_url("**/#agents-live")
    assert not await page.locator("[data-section=people], [data-section=executors], option[value=people]").count()
    assert not await team.get_by_role("heading", name="Участники").count()
    assert await fits(page)
    await shot(page, f"{width}-directory-{fragment[1:]}")
    # a saved link with the old key still opens the directory
    await page.evaluate("location.hash = 'tasks'")
    await window(page, "office").locator("[data-view=tasks]").wait_for()
    await page.evaluate("location.hash = 'people'")
    await page.wait_for_url("**/#agents-live")
    # people of Vera's memory is another screen
    await page.evaluate("location.hash = 'vera-people'")
    await page.wait_for_url("**/#vera-people")
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_in", [False, True])
async def test_old_page_address_redirects_without_data(sqlite_db, monkeypatch, signed_in):
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://console.example")
    async with client(console_app(), signed_in=signed_in) as http:
        response = await http.get("/console/people?next=https://invalid.example")
    assert response.status_code == 303 and not response.content
    assert response.headers["location"] == "https://console.example/#agents-live"
    assert "no-store" in response.headers["cache-control"] and "set-cookie" not in response.headers


def test_no_link_to_the_removed_screen_remains():
    from dashboard.console.pages import STATIC_DIR

    old = re.compile(r"""open(?:\(|:\[)[^)\]\n]*["'](?:people|executors)["']|#(?:people|executors)\b"""
                     r"""|\[\s*["'](?:people|executors)["'],\s*["']|разделе «Участники»""")
    found = {path.name for path in STATIC_DIR.rglob("*.js") if old.search(path.read_text(encoding="utf-8"))}
    # the login page keeps an old fragment only to pass it on; apps.js maps it to the new screen
    assert found - {"return-card.js", "apps.js"} == set()
    apps = (STATIC_DIR / "js/apps.js").read_text(encoding="utf-8")
    assert old.findall(apps) == ['["people", "', '["executors", "']


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375, 1280])
async def test_directory_and_passports(served, chromium, monkeypatch, width):
    monkeypatch.setitem(WIDTHS, width, 840)
    await tasks.claim(room="main", task_id="agent-page", title="Проверка результата",
                      agent="dot", session="Acer_Office", lease_seconds=600)
    await tasks.update(room="main", task_id="agent-page", agent="dot",
                       fencing_token=1, responsible="Acer_Office")
    await messages.post_message(room="main", message_id="cloud", from_agent="dot",
                                from_session="Remote_Cloud", body="не для паспорта")
    page, problems = await open_console(chromium, served, width, "#executors")
    page.set_default_timeout(5500)
    team = window(page, "team")
    content = team.locator(".content")
    panel = team.locator(".am-panel")
    directory = await open_directory(page, "Проверка результата")
    rows = directory.locator(".ag-found")
    await rows.filter(has_text="Codex, Acer: Офис").click()
    await expect(panel.get_by_role("button", name="Проверка результата · В работе")).to_be_visible()
    assert "Acer · по имени сессии" in await panel.inner_text()
    assert await fits(page)
    await shot(page, f"{width}-agent-passport")
    await panel.get_by_role("button", name="К списку", exact=True).click()
    await directory.get_by_role("searchbox").fill("Remote_Cloud")
    await rows.filter(has_text="Codex, облако").click()
    assert "Облако · по имени сессии" in await panel.inner_text()
    assert "не для паспорта" not in await panel.inner_text()
    await panel.get_by_role("button", name="К списку", exact=True).click()
    await directory.get_by_role("searchbox").fill("codex-sub")
    await rows.filter(has_text="Атлас").click()
    await expect(panel.get_by_role("button", name="Дать задание")).to_be_visible()
    await expect(page.locator('.ag-found[aria-label="Атлас"]')).to_have_attribute("aria-pressed", "true")
    assert await fits(page)
    await shot(page, f"{width}-profile")
    await panel.get_by_role("button", name="Профиль и инструменты").click()
    panel = team.locator(".inspector")
    await panel.get_by_text("Паспорт агента").wait_for()
    assert "codex-sub/test" in await panel.inner_text()
    await page.keyboard.press("Escape")

    child = {**ATLAS, "agent_def_id": "junior", "name": "Редактор",
             "policy": {**ATLAS["policy"], "lead": "atlas", "role": "Автор"}}
    data = {**STUDIO["team"], "agents": [child, ATLAS]}
    await page.route(re.compile("/api/studio/team$"), lambda route: route.fulfill(json=data))
    await page.goto(f"{served}/console/?map=1#department")
    await content.locator("li:has(> [data-profile=atlas]) > ul [data-profile=junior]").wait_for()
    assert await content.locator("[data-profile=junior]").count() == 1
    for session in ("Acer_Office", "Remote_Cloud"):
        assert await content.locator(f"[data-agent=dot][data-session={session}]").count() == 1
    assert await content.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-agent-map")
    await content.locator("[data-profile=junior]").click()
    await panel.locator(".ag-facts").get_by_text("Атлас").wait_for()
    assign = panel.get_by_role("button", name="Дать задание")
    assignment = page.get_by_role("dialog", name="Задание для Редактор", exact=True)
    path = "**/api/department/manual"
    await page.route(path, lambda route: route.fulfill(json={"id": "mock-assignment"}))
    await assign.click()
    prompt = assignment.get_by_label("Задание", exact=True)
    await expect(prompt).to_be_focused()
    await page.keyboard.press("Escape")
    await expect(assignment).to_be_hidden()
    await expect(assign).to_be_focused()
    await assign.click()
    await prompt.fill("Собери выжимку")
    await assignment.get_by_label("Приоритет").select_option("batch")
    async with page.expect_response(path) as submitted:
        await assignment.get_by_role("button", name="Запустить", exact=True).click()
    request = (await submitted.value).request
    assert request.method == "POST"
    payload = request.post_data_json
    assert re.fullmatch(r"[0-9a-f-]{36}", payload.pop("request_id"))
    assert payload == {"agent": "junior", "prompt": "Собери выжимку", "priority": "batch", "version": child["version"]}
    await expect(assignment).to_be_hidden()
    await expect(page).to_have_url(re.compile("#dispatch$"))
    assert problems == []


@pytest.mark.asyncio
async def test_desktop_groups_registry_and_opens_passport(served, chromium):
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    at = now.isoformat()
    work = [{"registration_reference": "acer", "online": True, "confirmed": True, "tasks": [
        {"room": "main", "task_id": "T1", "title": "Проверка отчёта",
         "last_progress_at": (now - timedelta(minutes=7)).isoformat()},
    ]}]
    common = {"principal": "claude", "alive": True, "presence": "free",
              "status": "ready", "status_source": "probe", "last_seen_at": at,
              "claimed_projects": [], "verified_projects": [], "configured_model": "claude-sub/test"}
    records = [
        {**common, "label": "Acer_Office", "account": "claude", "reference": "acer", "machine": "Acer"},
        {**common, "label": "PM_Astra_Cloud", "account": "claude", "reference": "cloud", "machine": "Облако",
         "status": "offline", "alive": False, "presence": "offline"},
        {**common, "label": "Без паспорта", "account": None, "reference": "legacy", "status": "instance_only",
         "quota_report": "low"},
    ]
    for label in ("A", "B"):
        work.append({"registration_reference": "cloud", "tasks": [
            {"room": "main", "task_id": label, "title": "Неоднозначная связь"},
        ]})
    for number, person in enumerate(work):
        person.update(agent="claude", session=("Acer_Office", "Cloud_A", "Cloud_B")[number], online=True, assigned=[])
    page, problems = await open_console(chromium, served, 375)
    page.set_default_timeout(5500)
    await page.route("**/api/names", lambda route: route.fulfill(json={"claude/acer_office": "Acer_Office"}))
    await page.route(re.compile(r"/api/overview(?:[?]|$)"), lambda route: route.fulfill(json={
        "executors": work, "registrations": records, "generated_at": at, "flow": [], "sla_days": [],
    }))
    await page.reload()
    await page.locator(".desk-metric[aria-controls='desk-people']").click()
    present = page.get_by_role("region", name="Исполнители по аккаунтам")
    assert not await page.locator(".desk-metrics").get_by_text("Поток событий", exact=True).count()
    group = present.locator('[data-key="account:claude"]')
    await group.locator('[data-key="acer"][data-state="online"]').wait_for()
    assert not await group.get_by_text("PM_Astra_Cloud").count()
    assert await group.locator(".desk-work").count() == 1
    assert "Проверка отчёта · отметка 7 мин назад" in (
        await group.locator('[data-key="acer"] .desk-work').inner_text()
    ).replace("\xa0", " ")
    await present.locator('[data-key="unverified"]').get_by_text("На исходе (самоотчёт)", exact=False).wait_for()
    assert await group.get_by_text("Остаток: нет данных", exact=True).count() == 1
    assert not await page.locator('link[href$="/agents.css"]').count()
    await group.get_by_text("Acer_Office").click()
    panel = window(page, "team").locator(".am-panel")
    await expect(panel.get_by_role("heading", name="Acer_Office")).to_be_visible()
    await expect(panel.get_by_role("button", name="Проверка отчёта · В работе")).to_be_visible()
    assert page.url.endswith("#agents-live")
    assert not problems
