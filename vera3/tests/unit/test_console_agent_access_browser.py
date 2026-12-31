"""«Доступ агентов» и «Подключения» в настоящем Chromium: права клиентов хаба меняет живой сервер.

Права внутренних агентов подменены: их каталог зависит от внешнего SnifferBot.
"""
from __future__ import annotations

import asyncio
import re

import pytest
import test_console_browser as browser
from playwright.async_api import expect
from vera_shared.db.models_hub import HubAgentRow, HubCategoryRow, HubUpstreamRow

pytestmark = pytest.mark.asyncio
served = browser.served
chromium = browser.chromium
TOOL, ROLE = "tool:vera:dispatcher", "role:vera:secretary"


class Inner:
    """Внутренние агенты: два субъекта, один вызываемый коннектор и один источник входящих."""

    def __init__(self) -> None:
        self.rights: dict[str, list[str]] = {TOOL: [], ROLE: []}
        self.fail = False

    async def answer(self, route) -> None:
        if route.request.method == "POST":
            if self.fail:
                await route.fulfill(status=500, json={"detail": "hidden-detail"})
                return
            body = route.request.post_data_json
            self.rights[body["subject_id"]] = [body["connector_id"]] if body["grant"] else []
            await route.fulfill(json={"subject": self.subject(body["subject_id"], "x")})
            return
        await route.fulfill(json={
            "connectors": [{"id": "vera/memory", "title": "Память", "enabled": True, "state": "ok", "reason": None},
                           {"id": "source:gmail", "title": "Почта Gmail", "enabled": False, "state": "needs_setup",
                            "reason": "Источник входящих"}],
            "subjects": [self.subject(TOOL, "Диспетчер"), self.subject(ROLE, "Секретарь")], "unavailable": []})

    def subject(self, key: str, label: str) -> dict:
        allow = self.rights[key]
        return {"id": key, "label": label, "rev": 1, "allow": allow, "direct": allow, "inherited": []}


async def seed(sqlite_db, allow: list[str]) -> None:
    async with sqlite_db() as db:
        db.add(HubCategoryRow(id="work", title="Рабочие", sort=1))
        for ident, project, slug, title in [(1, "vera", "memory", "Память"), (2, "aib", "broker", "Брокер")]:
            db.add(HubUpstreamRow(id=ident, project=project, slug=slug, title=title, category_id="work",
                                  url="http://fixture"))
        db.add(HubAgentRow(id=1, name="probe", token_hash="fixture-hash", token_prefix="vhub_abcd", allow=allow))


async def stored(sqlite_db) -> list[str]:
    async with sqlite_db() as db:
        return list((await db.get(HubAgentRow, 1)).allow)


async def open_access(chromium, served, width: int, inner: Inner):
    page, problems = await browser.open_console(chromium, served, width)
    await page.route("**/console/api/agents/connectors", inner.answer)
    await page.evaluate("location.hash = 'agent-access'")
    screen = browser.view(page, "agent-access")
    await expect(screen.get_by_role("heading", name="Доступ агентов", exact=True)).to_be_visible()
    return page, problems, screen


async def fits(page, screen) -> bool:
    inside = await screen.evaluate("node => node.scrollWidth <= node.clientWidth")
    return inside and await browser.no_sideways_scroll(page)


@pytest.mark.parametrize("width", [375, 768, 1280])
async def test_one_agent_and_its_connectors(served, chromium, sqlite_db, width):
    await seed(sqlite_db, ["*"])
    page, problems, screen = await open_access(chromium, served, width, Inner())
    try:
        for group in ("Внешние агенты", "Агенты Веры"):
            await expect(screen.get_by_role("heading", name=group, exact=True)).to_be_visible()
        await screen.get_by_role("searchbox", name="Найти агента").fill("prob")
        await expect(screen.get_by_role("button", name=re.compile("^Диспетчер"))).to_have_count(0)
        await screen.get_by_role("button", name=re.compile("^probe")).click()
        await expect(screen.get_by_role("heading", name="probe", exact=True)).to_be_visible()
        await expect(screen.get_by_role("heading", name="Рабочие", exact=True)).to_be_visible()
        await expect(screen.get_by_text("Почта Gmail")).to_have_count(0)
        memory = screen.get_by_role("switch", name="Доступ · Память · probe", exact=True)
        await expect(memory).to_have_attribute("aria-checked", "true")
        assert await fits(page, screen)
        await browser.shot(page, f"agent-access-{width}")

        # общий доступ сначала объясняем, и отказ ничего не меняет
        await memory.click()
        dialog = page.locator("dialog.sheet")
        await expect(dialog).to_contain_text("новые коннекторы он получает сам")
        await dialog.get_by_role("button", name="Отмена", exact=True).click()
        assert await stored(sqlite_db) == ["*"]
        await memory.click()
        await dialog.get_by_role("button", name="Забрать доступ", exact=True).click()
        await expect(memory).to_have_attribute("aria-checked", "false")
        assert await stored(sqlite_db) == ["aib/broker"]

        write = screen.get_by_role("switch", name="Чтение и запись · Брокер · probe", exact=True)
        await expect(write).to_have_attribute("aria-checked", "false")
        await write.focus()
        await page.keyboard.press("Space")
        await expect(write).to_have_attribute("aria-checked", "true")
        await expect(write).to_be_focused()
        assert await stored(sqlite_db) == ["aib/broker", "aib/broker:write"]

        await screen.get_by_role("button", name="Включить все нынешние", exact=True).click()
        await dialog.get_by_role("button", name="Включить", exact=True).click()
        await expect(memory).to_have_attribute("aria-checked", "true")
        assert await stored(sqlite_db) == ["aib/broker", "aib/broker:write", "vera/memory"]

        history = screen.locator("details", has_text="История доступа")
        await history.locator("summary").click()
        for said in ("Закрыт доступ: Память", "Новые коннекторы больше не открываются сами",
                     "Открыты чтение и запись: Брокер", "Открыт доступ: Память"):
            await expect(history.get_by_text(said, exact=True)).to_be_visible()
        await expect(history.locator("li")).to_have_count(3)
        await expect(history.locator("li").first).to_contain_text("Владелец")
        assert await fits(page, screen)
        await browser.shot(page, f"agent-access-log-{width}")

        back = screen.get_by_role("button", name="К списку агентов", exact=True)
        narrow = await screen.locator(".aa-list").is_hidden()
        assert narrow or width != 375
        assert not narrow or width != 1280
        if narrow:
            await back.click()
            await expect(screen.get_by_role("button", name=re.compile("^probe"))).to_be_focused()
            await expect(memory).to_be_hidden()
        else:
            await expect(back).to_be_hidden()
        assert problems == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_one_connector_and_everyone_with_access(served, chromium, sqlite_db, width):
    await seed(sqlite_db, ["vera/memory"])
    page, problems, screen = await open_access(chromium, served, width, Inner())
    try:
        await screen.get_by_role("button", name="По коннекторам", exact=True).click()
        await screen.get_by_role("button", name=re.compile("^Память")).click()
        await expect(screen.get_by_text("Есть доступ: probe", exact=True)).to_be_visible()
        dispatcher = screen.get_by_role("switch", name="Доступ · Память · Диспетчер", exact=True)
        await dispatcher.click()
        await expect(dispatcher).to_have_attribute("aria-checked", "true")
        both = screen.get_by_text(re.compile("^Есть доступ: (probe, Диспетчер|Диспетчер, probe)$"))
        await expect(both).to_be_visible()
        client = screen.get_by_role("switch", name="Доступ · Память · probe", exact=True)
        await client.click()
        await expect(client).to_have_attribute("aria-checked", "false")
        assert await stored(sqlite_db) == []
        assert await fits(page, screen)
        await browser.shot(page, f"agent-access-connector-{width}")
        assert problems == []
    finally:
        await page.context.close()


async def test_a_failed_change_is_said_and_the_real_state_is_shown(served, chromium, sqlite_db):
    await seed(sqlite_db, ["vera"])
    inner = Inner()
    page, _, screen = await open_access(chromium, served, 1280, inner)

    async def changed_meanwhile(route) -> None:
        async with sqlite_db() as db:
            (await db.get(HubAgentRow, 1)).allow = ["aib/broker"]
        await route.continue_()

    try:
        await page.route("**/console/api/vera/hub/access", lambda route: (
            changed_meanwhile(route) if route.request.method == "POST" else route.continue_()))
        await screen.get_by_role("button", name=re.compile("^probe")).click()
        broker = screen.get_by_role("switch", name="Доступ · Брокер · probe", exact=True)
        memory = screen.get_by_role("switch", name="Доступ · Память · probe", exact=True)
        await expect(broker).to_have_attribute("aria-checked", "false")
        await broker.click()
        alert = screen.get_by_role("alert")
        await expect(alert).to_contain_text("Не сохранено")
        await expect(broker).to_have_attribute("aria-checked", "true")
        await expect(memory).to_have_attribute("aria-checked", "false")
        assert await stored(sqlite_db) == ["aib/broker"]

        inner.fail = True
        await screen.get_by_role("button", name=re.compile("^Диспетчер")).click()
        await expect(alert).to_have_count(0)
        own = screen.get_by_role("switch", name="Доступ · Память · Диспетчер", exact=True)
        await own.click()
        await expect(alert).to_contain_text("Сервер не подтвердил изменение")
        await expect(own).to_have_attribute("aria-checked", "false")
        assert "hidden-detail" not in await screen.inner_text()
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_old_hub_addresses_lead_to_connections(served, chromium, sqlite_db, width):
    await seed(sqlite_db, ["*"])
    page, problems = await browser.open_console(chromium, served, width, "#hub")
    await page.route("**/console/api/agents/connectors", Inner().answer)
    # Низкое окно: без прокрутки заголовок серверов остаётся ниже края.
    await page.set_viewport_size({"width": width, "height": 420})

    async def late(route):
        # Аккаунты приходят после перехода и сдвигают экран.
        await asyncio.sleep(0.6)
        await route.continue_()

    await page.route("**/console/api/connectors", late)
    await page.reload()
    try:
        screen = browser.view(page, "connectors")
        office = browser.window(page, "office")
        for link in ("hub", "connected", "vera-hub-edit"):
            await page.evaluate("location.hash = 'tasks'")
            await page.wait_for_url("**/#tasks")
            await page.evaluate("link => { location.hash = link; }", link)
            await page.wait_for_url("**/#connectors")
            await expect(screen.get_by_role("heading", name="Инструменты агентов", exact=True)).to_be_in_viewport()
            await expect(screen.locator("[data-key='telegram']")).to_be_attached()
            await expect(screen.get_by_role("heading", name="Инструменты агентов", exact=True)).to_be_in_viewport()
        await expect(screen.locator("[data-key='vera/memory']")).to_be_visible()
        await page.evaluate("location.hash = 'hublog'")
        log = office.locator(".inspector [data-connector=hublog]")
        await expect(log.get_by_text("Вызовов через хаб ещё не было", exact=False)).to_be_visible()
        assert await fits(page, screen)
        for key in ("hub", "hublog", "connected", "vera-hub-edit"):
            await expect(page.locator(f"aside [data-section='{key}'], option[value='{key}']")).to_have_count(0)
        assert await office.locator(".subsections [data-tab]").all_text_contents() == ["Подключения", "Доступ агентов"]
        await office.get_by_role("button", name="Закрыть карточку").click()
        memory = await browser.open_connector(page, "vera/memory")
        await memory.get_by_role("button", name="Кому доступен", exact=True).click()
        access = browser.view(page, "agent-access")
        await expect(access.get_by_text("Есть доступ: probe", exact=True)).to_be_visible()
        assert problems == []
    finally:
        await page.context.close()


@pytest.mark.parametrize("width", [375, 1280])
async def test_role_contains_calls_and_only_readers_have_switches(served, chromium, sqlite_db, width):
    await seed(sqlite_db, [])

    class Grouped(Inner):
        def __init__(self):
            super().__init__()
            self.rights["tool:vera:draft"] = []

        def subject(self, key, label):
            row = super().subject(key, label)
            row.update(parent=ROLE if key.startswith("tool:vera:") else None,
                       connector_reader=key != TOOL)
            return row

        async def answer(self, route) -> None:
            if route.request.method != "GET":
                await super().answer(route)
                return
            await route.fulfill(json={
                "connectors": [{"id": "vera/memory", "title": "Память", "enabled": True, "state": "ok"}],
                "subjects": [self.subject(ROLE, "Секретарь"), self.subject(TOOL, "Диспетчер"),
                             self.subject("tool:vera:draft", "Черновик")], "unavailable": []})

    page, problems, screen = await open_access(chromium, served, width, Grouped())
    try:
        await expect(screen.get_by_role("button", name=re.compile("^Секретарь"))).to_be_visible()
        await expect(screen.locator("nav").get_by_role("button", name=re.compile("^Диспетчер"))).to_have_count(0)
        await screen.get_by_role("button", name=re.compile("^Секретарь")).click()
        dispatcher = screen.locator("details").filter(has=page.locator("summary", has_text="Диспетчер"))
        await dispatcher.locator("summary").click()
        await expect(dispatcher.get_by_text("Этот вызов не читает коннекторы.")).to_be_visible()
        await expect(dispatcher.get_by_role("switch")).to_have_count(0)
        draft = screen.locator("details").filter(has=page.locator("summary", has_text="Черновик"))
        await draft.locator("summary").click()
        toggle = draft.get_by_role("switch", name="Доступ · Память · Черновик", exact=True)
        await toggle.click()
        await expect(toggle).to_have_attribute("aria-checked", "true")
        assert await fits(page, screen)
        assert not problems
    finally:
        await page.context.close()
