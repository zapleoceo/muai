"""Единый список агентов, схема связей и паспорта в настоящем браузере."""
import re

import pytest
import test_console_browser as browser
from test_console_browser import ATLAS, STUDIO, WIDTHS, open_console, shot, window
from vera_shared.room import messages, tasks

served = browser.served
chromium = browser.chromium


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 1280])
async def test_registry_without_activity(served, chromium, monkeypatch, width):
    from vera_shared.office.registry import enrollment
    from vera_shared.room.lease_instances import register_instance

    monkeypatch.setitem(WIDTHS, width, 840)
    for label in ("North", "South"):
        issued = await register_instance(principal="fixture", label=label)
        await enrollment.office_hello("fixture", issued["instance"], enrollment.HelloClaim(
            "test", "desktop", "fixture", ("Sample",), registration_version=2))
    await enrollment.office_state("fixture", issued["instance"], "offline", "low", None)
    page, problems = await open_console(chromium, served, width, "#people")
    team = window(page, "team")
    content, panel = team.locator(".content"), team.locator(".inspector")
    await content.get_by_label("Команда или отдел").select_option("registry")
    assert await content.locator("[data-registration]").count() == 2
    await content.get_by_label("Статус участника").select_option("offline")
    assert await content.locator("[data-registration]").count() == 1
    await content.get_by_text("desktop · South", exact=True).click()
    await panel.get_by_text("Паспорт экземпляра").wait_for()
    copy = await panel.inner_text()
    for expected in ("Самоотчёт сессии", "По отчёту на исходе", "Нет данных", "Sample", "Нет подтверждения"):
        assert expected in copy
    assert issued["instance_id"] not in copy and issued["instance"] not in copy
    assert await panel.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-registration")
    await page.keyboard.press("Escape")
    await content.get_by_label("Статус участника").select_option("")
    await shot(page, f"{width}-registry")
    assert not problems
    await page.context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [320, 375, 1280])
async def test_directory_map_and_passports(served, chromium, monkeypatch, width):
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
    panel = team.locator(".inspector")
    await content.get_by_role("heading", name="Участники").wait_for()
    assert page.url.endswith("#people")
    assert await page.locator("[data-section=executors]").count() == 0
    search = content.get_by_role("searchbox", name="Поиск агентов")
    await search.fill("Проверка результата")
    await content.locator("[data-session=Acer_Office]").click()
    await panel.get_by_text("Паспорт сессии").wait_for()
    assert await panel.get_by_text("Проверка результата", exact=True).count() == 1
    assert "Acer · по имени сессии" in await panel.inner_text()
    assert await panel.evaluate("e => e.scrollWidth <= e.clientWidth + 2")
    await shot(page, f"{width}-agent-passport")
    await page.keyboard.press("Escape")
    await search.fill("Remote_Cloud")
    await content.locator("[data-session=Remote_Cloud]").click()
    assert "Облако · по имени сессии" in await panel.inner_text()
    assert "не для паспорта" not in await panel.inner_text()
    await page.keyboard.press("Escape")
    await search.fill("codex-sub")
    await content.locator("[data-profile=atlas]").click()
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
    common = {"principal": "claude", "alive": True, "status": "ready", "status_source": "probe", "last_seen_at": at,
              "claimed_projects": [], "verified_projects": [], "configured_model": "claude-sub/test"}
    records = [
        {**common, "label": "Acer_Office", "account": "claude", "reference": "acer", "machine": "Acer"},
        {**common, "label": "PM_Astra_Cloud", "account": "claude", "reference": "cloud", "machine": "Облако",
         "status": "offline"},
        {**common, "label": "Без паспорта", "account": None, "reference": "legacy", "status": "instance_only",
         "quota_report": "low"},
    ]
    for label in ("A", "B"):
        work.append({"registration_reference": "cloud", "tasks": [
            {"room": "main", "task_id": label, "title": "Неоднозначная связь"},
        ]})
    page, problems = await open_console(chromium, served, 375)
    page.set_default_timeout(5500)
    await page.route(re.compile(r"/api/overview$"), lambda route: route.fulfill(json={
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
    panel = window(page, "team").locator(".inspector")
    await panel.get_by_text("Паспорт экземпляра").wait_for()
    await panel.locator(".ag-facts").get_by_text("Acer", exact=True).wait_for()
    await page.wait_for_function("getComputedStyle(document.querySelector('.ag-facts')).display === 'grid'")
    assert page.url.endswith("#people")
    assert not problems
