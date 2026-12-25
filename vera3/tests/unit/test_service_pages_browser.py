"""Служебные страницы дашборда в настоящем Chromium: вход, подключение источников, согласие OAuth,
`/office/hourly` и закладки. Снаружи пульта других страниц нет, поэтому общий стиль и скрипт
проверяются здесь. Внешние сервисы подменены, данные выдуманы, база — SQLite."""
from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import test_console_browser as browser
import uvicorn
from console_kit import console_token
from dashboard import room_oauth_routes, slack_connect
from dashboard.app import app
from dashboard.auth import COOKIE_NAME, issue_session
from dashboard.console import session
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import JSONB
from test_console_browser import no_sideways_scroll, shot
from test_console_login_e2e import NginxMyZapleo
from test_dashboard_voice_command import CLIP, _view
from test_office_broker_close import _left_running, _marks
from test_office_broker_publication import env  # noqa: F401
from vera_shared.room import tasks
from vera_shared.voice_command_audio import StoredClip

chromium = browser.chromium
pytestmark = pytest.mark.asyncio
SIZES = {320: 720, 1280: 900}
widths = pytest.mark.parametrize("width", list(SIZES))


@asynccontextmanager
async def serve(application) -> AsyncIterator[str]:
    server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=0, log_level="warning",
                                           lifespan="off", timeout_graceful_shutdown=5))
    running = asyncio.create_task(server.serve())
    while not server.started:
        if running.done():
            running.result()
        await asyncio.sleep(0.02)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    server.should_exit = True
    await running


@pytest_asyncio.fixture
async def dashboard(sqlite_db, monkeypatch) -> AsyncIterator[str]:
    """Дашборд и пульт на разных адресах, как dima.veranda.my и my.zapleo.com."""
    monkeypatch.delenv("CONSOLE_LOGIN_HOSTS", raising=False)
    monkeypatch.setattr(JSONB.Comparator, "has_key", lambda self, key: func.json_extract(
        self.expr, f"$.{key}").is_not(None))  # оператора `?` из /office/hourly в SQLite нет
    async with serve(app) as old, serve(NginxMyZapleo(app)) as new:
        monkeypatch.setenv("DASHBOARD_BASE_URL", old)
        monkeypatch.setenv("CONSOLE_BASE_URL", new.replace("127.0.0.1", "localhost"))
        yield old


class Visit:
    """Вкладка, которая помнит ошибки консоли и все ответы 4xx/5xx своего адреса."""

    def __init__(self, page, base: str) -> None:
        self.page, self.base = page, base
        self.errors: list[str] = []
        self.failed: list[str] = []
        page.on("console", self._console)
        page.on("pageerror", self._pageerror)
        page.on("response", self._response)

    def _console(self, message) -> None:
        # о коде ответа судит _response: Chromium пишет ошибку и на саму страницу с 4xx
        if message.type == "error" and "Failed to load resource" not in message.text:
            self.errors.append(message.text)

    def _pageerror(self, error) -> None:
        # быстрый уход со страницы обрывает анимацию перехода между страницами, это не сбой
        if "ViewTransition" not in str(error):
            self.errors.append(str(error))

    def _response(self, response) -> None:
        if response.status >= 400 and not response.request.is_navigation_request():
            self.failed.append(f"{response.status} {response.url}")

    async def looks_right(self, name: str, status: int | None = None, response=None) -> None:
        await self.page.wait_for_load_state("load")
        if status is not None:
            assert response.status == status, name
        assert self.errors == [] and self.failed == [], name
        assert await no_sideways_scroll(self.page), f"{name}: страница шире экрана"
        await shot(self.page, name)


async def visit(chromium, base: str, width: int, *, signed_in: bool = True) -> Visit:
    context = await chromium.new_context(viewport={"width": width, "height": SIZES[width]},
                                         reduced_motion="reduce")
    if signed_in:
        await context.add_cookies([{"name": COOKIE_NAME, "value": issue_session()[0], "url": base}])
    await context.route("https://**", lambda route: route.fulfill(
        status=200, content_type="text/html", body="<h1>Внешняя страница</h1>"))
    await context.route("https://telegram.org/js/**", lambda route: route.fulfill(
        status=200, content_type="application/javascript",
        body="const b=document.createElement('button');b.textContent='Telegram';"
             "document.currentScript.after(b)"))
    page = await context.new_page()
    page.set_default_timeout(11000)
    return Visit(page, base)


async def styled(page) -> bool:
    """Общий стиль применился: отступы карточки страницы без меню или меню в строку."""
    return await page.evaluate("""() => {
      const menu = document.querySelector('nav.top');
      return menu ? getComputedStyle(menu).display === 'flex'
                  : getComputedStyle(document.querySelector('article')).paddingLeft !== '0px'
    }""")


async def refused_empty(page, button: str) -> None:
    """Пустое обязательное поле браузер не отправляет."""
    before = page.url
    await page.get_by_role("button", name=button, exact=True).click()
    assert page.url == before and await page.locator("input:invalid").count() > 0


@widths
async def test_login_and_signed_out_pages(dashboard, chromium, width):
    tab = await visit(chromium, dashboard, width, signed_in=False)
    response = await tab.page.goto(dashboard + "/login")
    await tab.page.get_by_role("button", name="Telegram").wait_for()
    assert await styled(tab.page)
    await tab.looks_right(f"login-{width}", 200, response)
    response = await tab.page.goto(dashboard + "/api/tg_login?id=1&hash=0")
    await tab.looks_right(f"login-refused-{width}", 403, response)
    await tab.page.get_by_role("link", name="вернуться").click()
    await tab.page.wait_for_url(dashboard + "/login")
    response = await tab.page.goto(dashboard + "/sources/slack/connect")
    await tab.page.get_by_role("link", name="Продолжить").wait_for()
    await tab.looks_right(f"connect-signed-out-{width}", 200, response)
    response = await tab.page.goto(dashboard + "/office/hourly")
    assert response.url == dashboard + "/login" and hops(response) == 1
    await tab.page.context.close()


@widths
async def test_telegram_code_and_password(dashboard, chromium, monkeypatch, width):
    import telethon
    import telethon.sessions
    from telethon.errors import SessionPasswordNeededError
    from vera_shared.telegram_accounts import telegram_slots

    class Client:
        session = None

        def __init__(self, *_a, **_k) -> None: ...
        async def connect(self) -> None: ...
        async def disconnect(self) -> None: ...

        async def send_code_request(self, _phone):
            return SimpleNamespace(phone_code_hash="h")

        async def sign_in(self, *a, password=None, **_k) -> None:
            if a and a[1] == "11111":
                raise ValueError("wrong code")
            if password is None:
                raise SessionPasswordNeededError(None)

        async def get_me(self):
            return SimpleNamespace(id=22)

    class Saved(telethon.sessions.StringSession):
        @staticmethod
        def save(_session) -> str:
            return "synthetic"

    monkeypatch.setattr(telethon, "TelegramClient", Client)
    monkeypatch.setattr(telethon.sessions, "StringSession", Saved)
    monkeypatch.setenv("TELEGRAM_API_ID", "1")
    monkeypatch.setenv("TELEGRAM_API_HASH", "mock")
    monkeypatch.setenv("TELEGRAM_PHONE", "")
    tab = await visit(chromium, dashboard, width)
    page = tab.page
    response = await page.goto(dashboard + "/sources/telegram/connect/new")
    assert page.url == dashboard + "/api/telegram/start?slot=new" and hops(response) == 1
    await refused_empty(page, "Выслать код")
    await tab.looks_right(f"telegram-phone-{width}")
    await page.get_by_label("Имя аккаунта").fill("Запасной")
    await page.get_by_label("Номер телефона").fill("+10000000002")
    await page.get_by_role("button", name="Выслать код").click()
    await page.get_by_role("heading", name="код из приложения").wait_for()
    await refused_empty(page, "Подтвердить")
    await tab.looks_right(f"telegram-code-{width}")
    await page.locator("[name=code]").fill("11111")
    await page.get_by_role("button", name="Подтвердить").click()
    await page.get_by_text("Не удалось войти").wait_for()
    await tab.looks_right(f"telegram-code-wrong-{width}")
    await page.locator("[name=code]").fill("22222")
    await page.get_by_role("button", name="Подтвердить").click()
    await page.get_by_role("heading", name="облачный пароль").wait_for()
    await tab.looks_right(f"telegram-password-{width}")
    await page.locator("[name=password]").fill("synthetic")
    await page.get_by_role("button", name="Войти").click()
    await page.get_by_role("heading", name="Telegram подключён").wait_for()
    await tab.looks_right(f"telegram-done-{width}")
    assert [slot.name for slot in await telegram_slots()] == ["Запасной"]
    await page.context.close()


@widths
async def test_instagram_login_and_code(dashboard, chromium, sqlite_db, monkeypatch, width):
    import instagrapi
    from instagrapi.exceptions import TwoFactorRequired

    class Client:
        user_id = None

        def login(self, _user, _password, verification_code=""):
            if verification_code == "000000":
                return False
            if not verification_code:
                raise TwoFactorRequired("code")
            self.user_id = 5
            return True

        def get_settings(self) -> dict:
            return {}

    monkeypatch.setattr(instagrapi, "Client", Client)
    tab = await visit(chromium, dashboard, width)
    page = tab.page
    response = await page.goto(dashboard + "/sources/instagram/connect")
    assert hops(response) == 1
    await refused_empty(page, "Войти")
    await tab.looks_right(f"instagram-{width}")
    await page.get_by_label("Имя пользователя").fill("synthetic")
    await page.get_by_label("Пароль").fill("synthetic")
    await page.get_by_role("button", name="Войти").click()
    await page.get_by_role("heading", name="код подтверждения").wait_for()
    await refused_empty(page, "Подтвердить")
    await page.get_by_label("Код подтверждения").fill("000000")
    await page.get_by_role("button", name="Подтвердить").click()
    await page.get_by_text("Instagram не подтвердил подключение").wait_for()
    await tab.looks_right(f"instagram-code-{width}")
    await page.get_by_label("Код подтверждения").fill("123456")
    await page.get_by_role("button", name="Подтвердить").click()
    await page.get_by_text("Instagram подключён").wait_for()
    await tab.looks_right(f"instagram-done-{width}")
    await disconnected(tab, "instagram", width)


async def disconnected(tab: Visit, key: str, width: int) -> None:
    """Отключить источник кнопкой страницы: состояние меняется, дальше открывается пульт."""
    from dashboard.source_state import state_of

    page = tab.page
    assert (await state_of(key)).connected
    response = await page.goto(f"{tab.base}/api/sources/{key}/disconnect")
    await tab.looks_right(f"{key}-disconnect-{width}", 200, response)
    await page.get_by_role("button", name="Отключить", exact=True).click()
    await page.wait_for_url(re.compile(r"^http://localhost:\d+/"))
    assert not (await state_of(key)).connected
    await page.context.close()


@widths
async def test_slack_token_and_disconnect(dashboard, chromium, monkeypatch, width):
    async def verify(token: str):
        if token == "xoxp-bad":
            return {}, slack_connect._REASONS["invalid_auth"]
        return {"team_id": "T1", "team": "Synthetic", "user_id": "U1", "user": "owner"}, None

    monkeypatch.setattr(slack_connect, "verify", verify)
    tab = await visit(chromium, dashboard, width)
    page = tab.page
    response = await page.goto(dashboard + "/sources/slack/connect")
    assert hops(response) == 1
    await refused_empty(page, "Проверить и подключить")
    await tab.looks_right(f"slack-{width}")
    await page.locator("[name=token]").fill("xoxp-bad")
    await page.get_by_role("button", name="Проверить и подключить").click()
    await page.get_by_text("токен не принят").wait_for()
    await tab.looks_right(f"slack-refused-{width}")
    await page.locator("[name=token]").fill("xoxp-good")
    await page.get_by_role("button", name="Проверить и подключить").click()
    await page.wait_for_url(re.compile(r"^http://localhost:\d+/"))
    await disconnected(tab, "slack", width)


@widths
async def test_google_consent_answers(dashboard, chromium, width):
    tab = await visit(chromium, dashboard, width)
    for name, path, status in (
            ("gmail-denied-without-state", "/api/gmail/oauth/callback?error=access_denied", 403),
            ("gmail-stale", "/api/gmail/oauth/callback?code=x&state=bad", 403),
            ("calendar-stale", "/api/gmail/oauth/callback?code=x&state=calendaroauth:bad", 403)):
        response = await tab.page.goto(dashboard + path)
        assert await styled(tab.page)
        await tab.looks_right(f"{name}-{width}", status, response)
    await tab.page.context.close()


@widths
@pytest.mark.parametrize("realm", ["room", "memory", "hub", "telegram"])
async def test_oauth_consent_reaches_the_client(dashboard, chromium, monkeypatch, width, realm):
    from vera_shared import telegram_duet as duet

    sent: list[dict] = []

    async def internal(method: str, **fields) -> httpx.Response:
        if method == "POST":
            sent.append(fields)
            return httpx.Response(200, json={"redirect_uri": "https://client.example/callback?code=x"})
        return httpx.Response(200, json={
            "realm": realm, "client_name": "Synthetic", "client_id": "0b9f6c1e-6d0f-4b7a-9d55-2f1f0a1c7e11",
            "redirect_uri": "https://client.example/callback", "actors": ["claude", "dot"],
            "source_kinds": ["agent", "service"], "scopes": [duet.READ, duet.SEND, duet.DIRECT, duet.RULES]})

    monkeypatch.setenv("ROOM_OAUTH_ENABLED", "1")
    monkeypatch.setattr(room_oauth_routes, "ORIGIN", dashboard)
    monkeypatch.setattr(room_oauth_routes, "_internal", internal)
    tab = await visit(chromium, dashboard, width)
    response = await tab.page.goto(dashboard + "/room/oauth/consent?ticket=t1")
    await tab.looks_right(f"consent-{realm}-{width}", 200, response)
    await tab.page.locator("[name=actor]").select_option("dot")
    # адрес после 303 Playwright не подменяет, поэтому смотрим на сам запрос к клиенту
    async with tab.page.expect_request("https://client.example/callback?code=x"):
        await tab.page.locator("button[type=submit]").click()
    assert tab.errors == [] and [(s["ticket"], s["actor"]) for s in sent] == [("t1", "dot")]
    await tab.page.context.close()


@widths
async def test_hourly_closes_a_reconciled_broker_run(
        dashboard, chromium, sqlite_db, env, width):  # noqa: F811
    await _left_running(sqlite_db)
    tab = await visit(chromium, dashboard, width)
    page = tab.page
    response = await page.goto(dashboard + "/office/hourly")
    assert await styled(page)
    await tab.looks_right(f"hourly-{width}", 200, response)
    await page.locator("button[data-detail$='/main/t1']").first.click()
    close = page.get_by_role("button", name="Прогон сверен, закрыть")
    await close.wait_for()
    await tab.looks_right(f"hourly-detail-{width}")
    asked: list[str] = []

    async def accept(dialog) -> None:
        asked.append(dialog.message)
        await dialog.accept()

    page.on("dialog", accept)
    await close.click()  # причина пуста: браузер не отправляет и не спрашивает
    assert asked == []
    await page.get_by_label("Что показала сверка прогона").fill("Проверено у брокера")
    if await page.locator("[name=run_ended]").count():
        await page.locator("[name=run_ended]").check()
    await close.click()
    await page.locator(".kb-act-result", has_text="Готово").wait_for()
    assert len(asked) == 1 and await close.count() == 0
    assert await page.locator("dialog.dlg[open]").count() == 0  # второй вопрос поверх первого
    assert (await _marks(sqlite_db))[-1]["state"] == "checked"
    await tab.looks_right(f"hourly-run-closed-{width}")
    await page.get_by_role("button", name="Закрыть").click()
    await page.wait_for_load_state("load")
    await tab.looks_right(f"hourly-after-close-{width}")
    await page.context.close()


@widths
async def test_hourly_shows_closed_cards_only_on_request(dashboard, chromium, width):
    held = await tasks.claim(room="main", task_id="T-a", agent="codex", lease_seconds=900,
                             session="s", title="Задача T-a")
    await tasks.release(room="main", task_id="T-a", agent="codex",
                        fencing_token=held["fencing_token"], status="done")
    tab = await visit(chromium, dashboard, width)
    page = tab.page
    card = page.locator("button[data-detail$='/main/T-a']")
    await page.goto(dashboard + "/office/hourly")
    assert await card.count() == 0
    response = await page.goto(dashboard + "/office/hourly?show_closed=true")
    assert await card.count() == 1
    await tab.looks_right(f"hourly-closed-shown-{width}", 200, response)
    await page.context.close()


@widths
async def test_file_upload_page_and_logout(dashboard, chromium, monkeypatch, width):
    monkeypatch.setenv("OFFICE_DASHBOARD_FILE_UPLOADS", "1")
    tab = await visit(chromium, dashboard, width)
    page = tab.page
    response = await page.goto(dashboard + "/office/files")
    assert await styled(page)
    await refused_empty(page, "Передать")
    await tab.looks_right(f"files-{width}", 200, response)
    await page.get_by_label("Файл").set_input_files(
        {"name": "a.txt", "mimeType": "text/plain", "buffer": b"synthetic"})
    await page.get_by_role("button", name="Передать").click()
    await page.get_by_text("Файл доступен исполнителю").wait_for()
    await tab.looks_right(f"files-sent-{width}")
    await page.get_by_role("link", name="Выйти везде").click()
    await page.get_by_role("heading", name="Выйти везде?").wait_for()
    await tab.looks_right(f"logout-all-{width}")
    await page.get_by_role("button", name="Выйти везде").wait_for()
    await page.goto(dashboard + "/office/files")
    await page.get_by_role("button", name="Выйти").click()
    await page.wait_for_url(dashboard + "/login")
    assert COOKIE_NAME not in {c["name"] for c in await page.context.cookies()}
    await page.context.close()


@widths
async def test_voice_command_page(dashboard, chromium, monkeypatch, width):
    from dashboard import voice_command_routes as routes

    async def load(_id):
        return _view(StoredClip(size_bytes=1234, duration_ms=4200, sha256="a" * 64))

    async def content(_id):
        return CLIP

    monkeypatch.setattr(routes, "load_command_view", load)
    monkeypatch.setattr(routes, "clip_content", content)
    tab = await visit(chromium, dashboard, width)
    response = await tab.page.goto(dashboard + "/voice/commands/vc-1")
    assert await styled(tab.page)
    await tab.page.get_by_role("button", name="Удалить клип").wait_for()
    await tab.looks_right(f"voice-{width}", 200, response)
    await tab.page.context.close()


def hops(response) -> int:
    """Сколько перенаправлений прошёл браузер до этой страницы."""
    count, request = 0, response.request
    while request.redirected_from:
        count, request = count + 1, request.redirected_from
    return count


OLD = {"/": "summary", "/tasks": "tasks", "/events": "vera-events", "/events/123": "event:123",
       "/sources": "connectors", "/sources/gmail": "connectors", "/sources/gmail/panel": "connectors",
       "/settings": "processing", "/approvals": "vera-approvals", "/hub": "hub", "/graph": "vera-people",
       "/entities/duplicates": "vera-dupes", "/people": "agents-live", "/search-ui": "vera-search",
       "/_progress": "vera-progress", "/tasks/main/T-1": "task:main:T-1", "/office/hourly/mobile": "summary",
       "/office/hourly/mobile/main/T-1": "task:main:T-1"}


@pytest.mark.parametrize("same_host", [False, True], ids=["two-hosts", "same-host"])
@pytest.mark.parametrize("signed_in", [True, False], ids=["owner", "stranger"])
async def test_old_addresses_reach_the_console_in_one_hop(
        dashboard, chromium, monkeypatch, signed_in, same_host):
    if same_host:
        monkeypatch.setenv("CONSOLE_BASE_URL", dashboard)
    home = dashboard + "/console" if same_host else session.console_base_url()
    tab = await visit(chromium, dashboard, 1280, signed_in=signed_in)
    if signed_in:
        await tab.page.context.add_cookies([
            {"name": session.CONSOLE_COOKIE, "value": console_token(), "url": home}])
    for path, section in OLD.items():
        await tab.page.goto("about:blank")
        response = await tab.page.goto(dashboard + path, wait_until="commit")
        assert (response.status, hops(response)) == (200, 1), path
        assert response.url.split("#")[0] == home + "/", path
        assert response.request.redirected_from.url == dashboard + path, section
    await tab.page.context.close()


@pytest.mark.parametrize("console_signed_in", [True, False])
async def test_login_through_the_console_host_has_no_loop(
        dashboard, chromium, monkeypatch, console_signed_in):
    """Виджет живёт на пульте: `/office/hourly` без сессии уходит в пульт и там останавливается."""
    monkeypatch.setenv("CONSOLE_LOGIN_HOSTS", "localhost")
    home = session.console_base_url()
    tab = await visit(chromium, dashboard, 1280, signed_in=False)
    if console_signed_in:
        await tab.page.context.add_cookies([
            {"name": session.CONSOLE_COOKIE, "value": console_token(), "url": home}])
    response = await tab.page.goto(dashboard + "/office/hourly", wait_until="commit")
    assert response.status == 200 and response.url.split("#")[0] == home + "/"
    assert hops(response) == (5 if console_signed_in else 3)
    await tab.page.context.close()
