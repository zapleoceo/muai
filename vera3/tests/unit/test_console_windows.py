"""K2 «Окна поверх рабочего стола»: положение и размер окон на сервере (настройка `windows`).

Серверная часть — по списку замечаний DOT: область (только владелец, только своя настройка),
повтор без изменений, сброс как откат, нет лишнего в хранимом, пульт без сохранённого работает.
Браузерная — дашборд виден под окнами, несколько окон, сохранение и откат при сбое.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console import prefs, prefs_repo, window_prefs

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio

URL = "/console/api/prefs/windows"
JS = Path(window_prefs.__file__).parent / "static" / "js"


def windows(at: int = 100, **wins) -> dict:
    return {"v": 1, "at": at, "wins": wins or {"office": {"rect": [10, 20, 900, 600], "max": False}}}


async def put(c, value, key: str = "windows"):
    return await c.put(f"/console/api/prefs/{key}", json={"value": value})


# --- серверная часть ---------------------------------------------------------------------

async def test_scope_per_owner_only_signed_in_owner_and_only_own_key(sqlite_db):
    await put_board_first(sqlite_db)
    async with client(console_app(), signed_in=False) as anonymous:
        assert (await anonymous.get("/console/api/prefs")).status_code == 401
        assert (await put(anonymous, windows())).status_code == 401
    async with client(console_app()) as owner:
        foreign = await owner.put(URL, json={"value": windows()}, headers={"origin": "https://evil.example"})
        assert foreign.status_code == 403
        saved = (await put(owner, windows())).json()["prefs"]
        # правка окон не трогает чужие настройки
        assert saved["board"] == {"column": "work"}
        assert saved["windows"]["wins"].keys() == {"office"}
        # окна не из списка приложений (а не «всё, кроме X») не принимаются
        unknown = await put(owner, windows(admin={"rect": [0, 0, 1, 1], "max": False}))
        assert unknown.status_code == 422


async def put_board_first(_db) -> None:
    async with client(console_app()) as owner:
        await put(owner, {"column": "work"}, key="board")


async def test_idempotent_save_repeat_changes_nothing_and_stale_never_overwrites_later(sqlite_db):
    async with client(console_app()) as c:
        first = (await put(c, windows(at=200))).json()
        again = (await put(c, windows(at=200))).json()
        assert again["prefs"] == first["prefs"]
        assert again["cursor"] == first["cursor"], "повтор не должен будить другие устройства"
        assert again["prefs"]["windows"]["rev"] == first["prefs"]["windows"]["rev"] == 1
        # повтор с опозданием (старая отметка) не затирает более позднее решение
        stale = (await put(c, windows(at=150, office={"rect": [0, 0, 300, 300], "max": True}))).json()
        assert stale["prefs"]["windows"] == first["prefs"]["windows"]
        newer = (await put(c, windows(at=300, office={"rect": [1, 2, 3, 4], "max": True}))).json()
        assert newer["prefs"]["windows"]["wins"]["office"] == {"rect": [1, 2, 3, 4], "max": True}


async def test_reset_to_defaults_is_the_exact_rollback(sqlite_db):
    async with client(console_app()) as c:
        before = (await c.get("/console/api/prefs")).json()["prefs"]
        await put(c, windows(at=1))
        saved = (await put(c, windows(at=2, team={"rect": [5, 5, 700, 500], "max": True}))).json()["prefs"]["windows"]
        await put_board(c)
        gone = (await put(c, None)).json()["prefs"]
        # раскладка пуста (окна по умолчанию), чужая настройка на месте, остальное как до окон
        assert gone["windows"]["wins"] == {} and gone["board"] == {"column": "work"}
        assert {k: v for k, v in gone.items() if k not in ("windows", "board")} == before
        # сброс виден другим устройствам как обычная правка: rev вырос, отметка не раньше прежней
        assert gone["windows"]["rev"] == saved["rev"] + 1 and gone["windows"]["at"] > saved["at"]
        assert (await c.get("/console/api/prefs")).json()["prefs"] == gone
        # повторный сброс ничего не меняет
        assert (await put(c, None)).json()["prefs"] == gone
        # клиентский сброс (явно пустая раскладка) после более ранней правки тоже проходит
        again = (await put(c, windows(at=gone["windows"]["at"] + 5))).json()["prefs"]["windows"]
        assert again["rev"] == gone["windows"]["rev"] + 1
        cleared = (await put(c, windows(at=again["at"] + 1, **{}) | {"wins": {}})).json()["prefs"]["windows"]
        assert cleared["wins"] == {} and cleared["rev"] == again["rev"] + 1


async def test_reset_with_nothing_saved_writes_nothing(sqlite_db):
    async with client(console_app()) as c:
        assert (await put(c, None)).json() == {"prefs": {}, "versions": {}, "cursor": ""}


async def race(first, second, at_a: int, at_b: int):
    """Две вкладки читают одну версию; вторая успевает записать до записи первой."""
    real = prefs_repo._snapshot
    calls = {"n": 0}

    async def snapshot(s, key):
        seen = await real(s, key)
        calls["n"] += 1
        if calls["n"] == 1:
            async with client(console_app()) as other:
                assert (await put(other, windows(at=at_b, **second))).status_code == 200
        return seen

    prefs_repo._snapshot = snapshot
    try:
        async with client(console_app()) as c:
            return (await put(c, windows(at=at_a, **first))).json()["prefs"]["windows"]
    finally:
        prefs_repo._snapshot = real


async def test_two_tabs_race_stale_write_does_not_overwrite_the_later_decision(sqlite_db):
    first = {"office": {"rect": [1, 1, 700, 500], "max": False}}
    second = {"office": {"rect": [9, 9, 800, 600], "max": True}}
    # вкладка A (at=200) прочитала пусто, B (at=300) записала раньше: A обязана увидеть чужое и отступить
    final = await race(first, second, at_a=200, at_b=300)
    assert final["wins"] == second and final["at"] == 300 and final["rev"] == 1
    async with client(console_app()) as c:
        assert (await c.get("/console/api/prefs")).json()["prefs"]["windows"] == final


async def test_two_tabs_race_later_write_wins_after_retry_and_rev_counts_both(sqlite_db):
    first = {"office": {"rect": [1, 1, 700, 500], "max": False}}
    second = {"office": {"rect": [9, 9, 800, 600], "max": True}}
    final = await race(first, second, at_a=400, at_b=300)
    assert final["wins"] == first and final["at"] == 400 and final["rev"] == 2


async def test_update_pref_gives_up_with_409_when_every_attempt_loses_the_race(sqlite_db, monkeypatch):
    async def never(*_a, **_k):
        return False

    monkeypatch.setattr(prefs_repo, "update_pref", never)
    async with client(console_app()) as c:
        assert (await put(c, windows())).status_code == 409


async def put_board(c) -> None:
    await put(c, {"column": "work"}, key="board")


async def test_no_secrets_stored_value_is_allowlisted_and_size_limited(sqlite_db):
    async with client(console_app()) as c:
        for bad in (
            {**windows(), "token": "ghp_secret"},
            windows(office={"rect": [0, 0, 1, 1], "max": False, "cookie": "sid=abc"}),
            windows(office={"rect": [0, 0, 1, "x"], "max": False}),
            windows(office={"rect": [0, 0, 1], "max": False}),
            windows(office={"rect": [0, 0, 1, 10**9], "max": False}),
        ):
            response = await put(c, bad)
            assert response.status_code == 422, bad
            assert "ghp_" not in response.text and "sid=abc" not in response.text
        assert (await c.get("/console/api/prefs")).json()["prefs"] == {}
        big = await put(c, {**windows(), "pad": "x" * (prefs.MAX_BYTES + 1)})
        assert big.status_code == 413
    stored = window_prefs.parse(windows()).model_dump()
    assert set(stored) == {"v", "rev", "at", "wins"} and set(stored["wins"]["office"]) == {"rect", "max"}


async def test_nothing_breaks_without_saved_prefs_server_side(sqlite_db):
    async with client(console_app()) as c:
        assert (await c.get("/console/api/prefs")).json() == {"prefs": {}, "versions": {}, "cursor": ""}
        assert (await put(c, None)).json()["prefs"] == {}
        assert (await c.get("/console/api/queue", params={"tab": "active"})).status_code == 200


async def test_window_ids_match_the_desk_apps():
    apps = (JS / "apps.js").read_text(encoding="utf-8")
    block = apps.split("export const APPS", 1)[1]
    ids = re.findall(r"^  ([a-z]+): \{", block, re.M)
    assert tuple(ids) == window_prefs.APPS == tuple(
        re.search(r"APP_IDS = \[(.*?)\]", (JS / "shell" / "layout.js").read_text(encoding="utf-8")).group(1)
        .replace('"', "").replace(" ", "").split(","))


# --- браузер -----------------------------------------------------------------------------

async def saved(page) -> dict:
    return await page.evaluate("fetch('api/prefs').then(r => r.json()).then(b => b.prefs.windows ?? null)")


async def drag_title(page, app: str, dx: int, dy: int) -> None:
    bar = await browser.window(page, app).locator(".titlebar strong").bounding_box()
    await page.mouse.move(bar["x"] + 20, bar["y"] + 5)
    await page.mouse.down()
    await page.mouse.move(bar["x"] + 20 + dx, bar["y"] + 5 + dy)
    async with page.expect_response(lambda r: r.request.method == "PUT" and "api/prefs/windows" in r.url) as done:
        await page.mouse.up()
    return await done.value


async def test_dashboard_stays_visible_and_updates_under_several_open_windows(served, chromium):
    page, problems = await browser.open_console(chromium, served, 1280)
    await browser.view(page, "summary").get_by_role("heading", name="Тебя ждёт 1 вопрос").wait_for()
    await browser.go(page, "office", "tasks")
    await page.locator("#dock [data-id='vera']").click()
    await browser.window(page, "vera").locator(".content h1").first.wait_for()
    assert await page.locator(".win:visible").count() == 2
    assert await page.locator("#launcher").is_visible()
    z = await page.evaluate("""() => Object.fromEntries([...document.querySelectorAll('.win')]
      .map(w => [w.dataset.win, +w.style.zIndex]))""")
    assert z["vera"] > z["office"] > 0 and await page.evaluate("+document.querySelector('#launcher').style.zIndex") == 0
    # клик по нижнему окну выводит его наверх (сначала сдвигаем верхнее, окна открываются в одном месте)
    grip = await browser.window(page, "vera").locator(".grip").bounding_box()
    await page.mouse.move(grip["x"] + 8, grip["y"] + 8)
    await page.mouse.down()
    await page.mouse.move(grip["x"] - 600, grip["y"] - 200)
    async with page.expect_response(lambda r: r.request.method == "PUT" and "api/prefs/windows" in r.url):
        await page.mouse.up()
    await browser.window(page, "office").locator(".titlebar").click(position={"x": 1000, "y": 20})
    assert await page.evaluate("document.querySelector('.win.front').dataset.win") == "office"
    # Плитки остаются на рабочем столе. Под окнами скрытый журнал не запрашивается.
    background = []
    page.on("request", lambda r: background.append(r.url) if "/api/inbox/feed" in r.url or r.url.endswith("/api/activity") else None)
    await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    await page.wait_for_load_state("networkidle")
    assert await page.locator("#launcher .desk-metrics").is_visible()
    assert not background
    assert problems == []


async def test_windows_geometry_saved_on_server_and_restored_after_reload(served, chromium):
    page, problems = await browser.open_console(chromium, served, 1280)
    await browser.go(page, "office", "tasks")
    await drag_title(page, "office", -40, 30)
    moved = await browser.window(page, "office").bounding_box()
    stored = await saved(page)
    assert stored["wins"]["office"]["rect"][0] == round(moved["x"] - (await page.locator("#stage").bounding_box())["x"])
    await page.reload()
    await browser.view(page, "tasks").wait_for()
    assert abs((await browser.window(page, "office").bounding_box())["x"] - moved["x"]) < 2
    assert problems == []


async def test_reset_sizes_writes_empty_layout_and_windows_return_to_defaults(served, chromium):
    page, _ = await browser.open_console(chromium, served, 1280)
    await browser.go(page, "office", "tasks")
    default = await browser.window(page, "office").bounding_box()
    await drag_title(page, "office", -60, 40)
    assert await saved(page)
    await page.locator("#bar").get_by_role("button", name=re.compile("Окна")).click()
    async with page.expect_response(lambda r: r.request.method == "PUT" and "api/prefs/windows" in r.url):
        await page.locator("#popover").get_by_role("button", name="Сбросить размеры").click()
    after_reset = await saved(page)
    assert after_reset["wins"] == {} and after_reset["rev"] >= 2
    after = await browser.window(page, "office").bounding_box()
    assert abs(after["x"] - default["x"]) < 2 and abs(after["y"] - default["y"]) < 2


async def test_failed_save_returns_window_to_confirmed_position_and_says_so(served, chromium):
    page, _ = await browser.open_console(chromium, served, 1280)
    await browser.go(page, "office", "tasks")
    before = await browser.window(page, "office").bounding_box()
    await page.route(re.compile(r"/console/api/prefs/windows"), lambda route: route.fulfill(
        status=500, content_type="application/json", body=json.dumps({"detail": "сбой"})))
    await drag_title(page, "office", -80, 50)
    await page.locator("#toast", has_text="не сохранилось").wait_for()
    after = await browser.window(page, "office").bounding_box()
    assert abs(after["x"] - before["x"]) < 2 and abs(after["y"] - before["y"]) < 2


async def test_nothing_breaks_without_saved_prefs_or_when_they_cannot_be_read(served, chromium):
    page, problems = await browser.open_console(chromium, served, 1280)
    await browser.go(page, "office", "tasks")
    assert await saved(page) is None
    assert await browser.window(page, "office").is_visible()
    await page.context.route(re.compile(r"/console/api/prefs$"), lambda route: route.fulfill(status=500, body="{}"))
    await page.reload()
    await browser.view(page, "tasks").wait_for()
    await browser.go(page, "office", "tasks")
    assert await browser.window(page, "office").is_visible()
    assert not [p for p in problems if "pageerror" in p]


# --- клиентский модуль layout.js без сети: подтверждено ровно то, что вернул сервер ---------

HARNESS = """
async ({script, wins}) => {
  const {createLayout} = await import("./static/js/shell/layout.js");
  const log = {reverts: 0, remotes: 0, fails: [], writes: []};
  let t = 1000;
  const server = {value: null};
  const io = {
    read: async () => ({prefs: server.value ? {windows: server.value} : {}}),
    write: async (value) => { log.writes.push(value); return script(value, server); },
    onRevert: () => { log.reverts += 1; }, onRemote: () => { log.remotes += 1; },
    fail: (text) => log.fails.push(text), delay: 1, now: () => (t += 10),
  };
  const layout = createLayout(io);
  await layout.load();
  return await wins(layout, log, server);
}
"""


async def run_layout(chromium, served, script: str, scenario: str):
    page, problems = await browser.open_console(chromium, served, 1280)
    result = await page.evaluate(
        "async ([script, wins]) => { const s = eval(script), w = eval(wins);"
        f" return ({HARNESS.strip()})({{script: s, wins: w}}); }}", [script, scenario])
    assert not problems
    return result


async def test_client_rejected_stale_put_is_not_confirmed_and_takes_the_server_layout(served, chromium):
    # сервер отвечает 200, но хранит чужое (rev 7): своё положение не «подтверждено», берём серверное
    result = await run_layout(
        chromium, served,
        """(value, server) => { server.value = {v: 1, rev: 7, at: 99999, wins: {team: {rect: [5, 6, 7, 8], max: true}}};
             return {prefs: {windows: server.value}}; }""",
        """async (layout, log) => {
             layout.set("office", {rect: [1, 2, 3, 4], max: false});
             await layout.flush();
             return {local: layout.state().wins, confirmed: layout.confirmed(), remotes: log.remotes, reverts: log.reverts};
           }""")
    assert result["confirmed"]["rev"] == 7 and result["confirmed"]["wins"] == {"team": {"rect": [5, 6, 7, 8], "max": True}}
    assert result["local"] == result["confirmed"]["wins"] and result["remotes"] == 1 and result["reverts"] == 0


async def test_client_unsent_changes_are_not_confirmed_by_an_earlier_answer(served, chromium):
    # пока первая запись в пути, владелец двигает окно ещё раз: ответ на первую не должен стереть вторую
    result = await run_layout(
        chromium, served,
        """async (value, server) => { await new Promise(r => setTimeout(r, 30));
             server.value = {...value, rev: (server.value?.rev ?? 0) + 1}; return {prefs: {windows: server.value}}; }""",
        """async (layout, log, server) => {
             layout.set("office", {rect: [1, 2, 3, 4], max: false});
             const first = layout.flush();
             layout.set("office", {rect: [9, 9, 9, 9], max: true});
             await first;
             const during = {local: layout.state().wins.office, confirmed: layout.confirmed().wins.office};
             await layout.flush();
             await new Promise(r => setTimeout(r, 60));
             return {during, final: layout.confirmed().wins.office, server: server.value.wins.office, writes: log.writes.length};
           }""")
    assert result["during"]["local"] == {"rect": [9, 9, 9, 9], "max": True}
    assert result["during"]["confirmed"] == {"rect": [1, 2, 3, 4], "max": False}
    assert result["final"] == result["server"] == {"rect": [9, 9, 9, 9], "max": True} and result["writes"] == 2


async def test_client_error_on_second_save_returns_to_the_first_confirmed_layout(served, chromium):
    result = await run_layout(
        chromium, served,
        """(value, server) => { if (value.wins.office.rect[0] === 50) throw new Error("сбой");
             server.value = {...value, rev: (server.value?.rev ?? 0) + 1}; return {prefs: {windows: server.value}}; }""",
        """async (layout, log) => {
             layout.set("office", {rect: [10, 10, 300, 300], max: false});
             await layout.flush();
             layout.set("office", {rect: [50, 50, 300, 300], max: false});
             await layout.flush();
             return {local: layout.state().wins.office, reverts: log.reverts, fails: log.fails};
           }""")
    assert result["local"]["rect"] == [10, 10, 300, 300], "возврат к первому подтверждённому, не к исходному"
    assert result["reverts"] == 1 and result["fails"] == ["Положение окон не сохранилось, вернул прежнее."]


async def test_client_reset_after_saved_edit_reaches_another_device(served, chromium):
    # устройство Б сохранило правку (rev 3), устройство А сбросило (rev 4, пусто): Б видит сброс по rev
    result = await run_layout(
        chromium, served,
        "(value, server) => ({prefs: {windows: server.value}})",
        """async (layout, log, server) => {
             server.value = {v: 1, rev: 3, at: 5000, wins: {office: {rect: [1, 2, 3, 4], max: false}}};
             await layout.load();
             const before = layout.state().wins;
             server.value = {v: 1, rev: 4, at: 5001, wins: {}};
             await layout.remote();
             return {before, after: layout.state().wins, remotes: log.remotes, rev: layout.confirmed().rev};
           }""")
    assert "office" in result["before"] and result["after"] == {} and result["remotes"] == 1 and result["rev"] == 4
