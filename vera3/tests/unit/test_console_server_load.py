"""Glances → numeric snapshot → owner-only API → responsive desktop."""
from __future__ import annotations

import json
import math
import os
import runpy
import time
from pathlib import Path

import pytest
import test_console_browser as browser
from console_kit import client, console_app
from dashboard.console import server_load
from playwright.async_api import expect

served = browser.served
chromium = browser.chromium
COLLECTOR = Path(__file__).resolve().parents[2] / "scripts" / "glances_snapshot.py"
NOW = 1_798_700_430  # 30 s after a minute has started
URL = "/console/api/server-load"
GIB = 2**30
METRICS = {
    "cores": [16.2, 50, 0, 100, 45, 12], "ram_used": 4 * GIB, "ram_total": 12 * GIB,
    "disk_used": 51 * GIB, "disk_total": 200 * GIB, "read_bps": 2048, "write_bps": 0,
    "rx_bps": 4096, "tx_bps": 1024,
}


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    path = tmp_path / "snapshot.json"
    monkeypatch.setattr(server_load, "SNAPSHOT", path)
    monkeypatch.setattr(server_load, "HISTORY", tmp_path / "history.csv")
    path.write_text(json.dumps(METRICS))
    return path


def test_glances_exports_only_host_counters(snapshot):
    module = runpy.run_path(str(COLLECTOR))
    raw = {
        "percpu": [{"total": value, "cpu_number": i} for i, value in reversed(list(enumerate(METRICS["cores"])))],
        "mem": {"total": 12 * GIB, "available": 8 * GIB},
        "fs": [{"mnt_point": "/boot"}, {"mnt_point": "/", "size": 200 * GIB, "used": 51 * GIB}],
        "diskio": [{"disk_name": "sda1"},
                   {"disk_name": "sda", "read_bytes": 20480, "write_bytes": 0, "time_since_update": 10}],
        "network": [{"interface_name": "docker0"},
                    {"interface_name": "eth0", "rx": 20480, "tx": 5120, "time_since_update": 5}],
    }
    lines = [f"{key}: {json.dumps(value)}\n" for key, value in raw.items()]
    snapshot.unlink()
    module["publish"](lines + lines[:3], snapshot)
    assert not snapshot.exists()
    module["publish"](lines + lines[:2] + ["processlist: []"] + lines, snapshot)
    assert json.loads(snapshot.read_text()) == METRICS


def glances_lines(busy):
    raw = {
        "percpu": [{"total": busy, "cpu_number": 0}, {"total": 0, "cpu_number": 1}],
        "mem": {"total": 4 * GIB, "available": 3 * GIB},
        "fs": [{"mnt_point": "/", "size": 200 * GIB, "used": 50 * GIB}],
        "diskio": [{"disk_name": "sda", "read_bytes": 100 * busy, "write_bytes": 0, "time_since_update": 10}],
        "network": [{"interface_name": "eth0", "rx": 50, "tx": 5, "time_since_update": 5}],
    }
    return [f"{key}: {json.dumps(value)}\n" for key, value in raw.items()]


def test_collector_appends_minute_averages(snapshot, monkeypatch):
    module = runpy.run_path(str(COLLECTOR))
    clock = iter([NOW, NOW + 10, NOW + 40])
    monkeypatch.setattr(time, "time", lambda: next(clock))
    lines = [line for busy in (0, 20, 40, 90) for line in glances_lines(busy)]
    module["publish"](lines, snapshot)
    assert server_load.HISTORY.read_text() == f"{NOW - 30},15.0,30.0,25.0,25.0,300,0,10,1\n"


def test_collector_keeps_last_rows(snapshot):
    module = runpy.run_path(str(COLLECTOR))
    remember = module["remember"]
    remember.__globals__.update(HISTORY_ROWS=2, HISTORY_BYTES=11)
    for row in ("one\n", "two\n", "three\n"):
        remember(server_load.HISTORY, row)
    assert server_load.HISTORY.read_text() == "two\nthree\n"


def test_history_is_averaged_with_gaps(snapshot, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    minute = NOW - 30
    old = f"{minute - 9 * 86400},99,99,99,99,9,9,9,9\n" * 9000
    server_load.HISTORY.write_text(old + "".join((
        f"{minute - 180},10,20,30,,100,0,5,5\n", f"{minute - 60},30,40,30,25.5,300,0,5,5\n")))
    hour = server_load.read_history("hour")
    assert (hour.start, hour.step) == (minute - 3600, 60)
    assert hour.series["cpu"][-4:] == [None, 10, None, 30]
    assert hour.series["disk"][-4:] == [None, None, None, 25.5]
    for period, points in (("day", 144), ("week", 168)):
        history = server_load.read_history(period)
        assert {len(values) for values in history.series.values()} == {points}
        assert max(v for v in history.series["cpu"] if v is not None) <= 30
        assert history.start + points * history.step > minute - 60


def test_history_without_file_is_empty(snapshot):
    assert set(server_load.read_history("day").series["cpu"]) == {None}


@pytest.mark.asyncio
async def test_only_owner_gets_numeric_load(sqlite_db, snapshot):
    snapshot.write_text(json.dumps({**METRICS, "internal": {"hostname": "private"}}))
    app = console_app()
    async with client(app, signed_in=False) as anon:
        assert (await anon.get(URL)).status_code == 401
    async with client(app) as owner:
        response = await owner.get(URL, params={"period": "hour"})
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        body = response.json()
        assert len(body.pop("history")["series"]["cpu"]) == 60
        assert body == {"enabled": True, "measured_at": int(snapshot.stat().st_mtime), "counters": METRICS}
        assert (await owner.get(URL, params={"period": "year"})).status_code == 422
        assert (await owner.post(URL)).status_code == 405


def test_missing_stale_invalid_data(snapshot):
    old = time.time() - 60
    os.utime(snapshot, (old, old))
    assert server_load.read_load().counters is None
    for raw in ("{", "x" * 9000, json.dumps({**METRICS, "cores": [120]}), json.dumps({**METRICS, "ram_total": 1})):
        snapshot.write_text(raw)
        assert server_load.read_load() == server_load.ServerLoad()
    snapshot.unlink()
    assert not server_load.read_load().enabled


def write_week():
    """A week of minutes with a daily wave and a three-hour outage."""
    now = int(time.time()) // 60 * 60
    rows = []
    for ago in range(7 * 1440, 0, -1):
        if 400 < ago < 580:
            continue
        wave = 1.3 + math.sin(ago / 229) + 0.25 * math.sin(ago / 17)
        spike = 60 if ago % 311 < 12 else 1
        rows.append(f"{now - ago * 60},{12 + 20 * wave:.1f},{20 + 30 * wave:.1f},{33 + 4 * wave:.1f},"
                    f"{25 + (10080 - ago) / 2000:.1f},{int(90000 * wave * spike + 90000)},{int(400000 * wave + 200000)},"
                    f"{int(60000 * wave + 40000)},{int(25000 * wave + 20000)}\n")
    server_load.HISTORY.write_text("".join(rows))


@pytest.mark.asyncio
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
@pytest.mark.parametrize("width", [375, 1280])
async def test_server_load_charts(served, chromium, snapshot, width, dark):
    write_week()
    page, problems = await browser.open_console(chromium, served, width)
    await page.evaluate("dark => localStorage.setItem('vera-os.dark', dark)", str(dark).lower())
    await page.clock.install()
    await page.reload(wait_until="domcontentloaded")
    await page.locator(".desk-grid").scroll_into_view_if_needed()  # ниже экрана блок не читается
    widget = page.get_by_role("region", name="Нагрузка сервера")
    await expect(widget.locator(".sparkline")).to_have_count(5)
    await expect(widget.get_by_role("slider")).to_have_count(0)  # full charts open on demand
    await expect(widget.get_by_role("button", name="Сутки")).to_have_attribute("aria-pressed", "true")
    rows = widget.locator(".load-row summary")
    await expect(rows.nth(1).locator("b")).to_have_text("33%")
    await expect(rows.nth(2).locator("b")).to_have_text(["2 КиБ/с", "0 Б/с"])
    assert await rows.evaluate_all("rows => rows.every(row => row.scrollWidth <= row.clientWidth)")
    if folder := os.environ.get("CONSOLE_SHOTS"):
        await widget.screenshot(path=str(Path(folder) / f"server-load-{width}-{'dark' if dark else 'light'}-closed.png"))
    await rows.nth(1).click()
    await expect(widget.locator("details[open]")).to_contain_text("33% · 4 из 12 ГиБ")
    await rows.nth(0).click()
    await expect(widget.locator("details[open]")).to_have_count(1)
    cpu = widget.get_by_role("slider", name="Процессор")
    await expect(cpu.locator(".line")).to_have_count(4)  # two series, each broken by the outage
    assert await widget.evaluate("el => el.scrollWidth <= el.clientWidth")
    if width < 850:
        sla = await page.get_by_role("region", name="SLA", exact=True).bounding_box()
        gantt = await page.locator(".desk-gantt").bounding_box()
        assert gantt["y"] >= sla["y"] + sla["height"]
    name = f"{width}-{'dark' if dark else 'light'}"

    async def shot(suffix):
        if folder := os.environ.get("CONSOLE_SHOTS"):
            await widget.screenshot(path=str(Path(folder) / f"server-load-{name}-{suffix}.png"))

    await shot("day")
    await browser.shot(page, f"server-load-{name}-page")
    await page.get_by_role("button", name="Ответить").first.wait_for()  # the question above moves the widget down
    await cpu.scroll_into_view_if_needed()
    await cpu.hover()
    tip = page.get_by_role("tooltip")
    await expect(tip).to_contain_text("Самое занятое ядро")
    await shot("hover")
    async with browser.answers(page, ["server-load"]):
        await page.clock.fast_forward(61_000)
    await expect(tip).to_be_visible()  # a refresh keeps the tooltip
    await page.mouse.move(0, 0)
    await expect(tip).to_be_hidden()
    await cpu.focus()
    await page.keyboard.press("Home")
    await expect(cpu).to_have_attribute("aria-valuenow", "0")
    for label, points in (("Неделя", 168), ("Час", 60)):
        await widget.get_by_role("button", name=label).click()
        await expect(cpu).to_have_attribute("aria-valuemax", str(points - 1))
        await shot("week" if points == 168 else "hour")
    assert not problems


@pytest.mark.asyncio
async def test_stopped_collector_shows_a_gap(served, chromium, snapshot):
    write_week()
    old = time.time() - 60
    os.utime(snapshot, (old, old))
    page, problems = await browser.open_console(chromium, served, 1280)
    await page.locator(".desk-grid").scroll_into_view_if_needed()  # ниже экрана блок не читается
    widget = page.get_by_role("region", name="Нагрузка сервера")
    await expect(widget.get_by_role("status")).to_have_text("Нет свежих данных")
    await expect(widget.locator(".load-now b").first).to_have_text("—")
    await expect(widget.locator(".sparkline path")).to_have_count(16)  # eight lines, each broken by the outage
    assert not problems


@pytest.mark.asyncio
async def test_covered_server_load_skips_desktop_refresh(served, chromium, snapshot):
    write_week()
    page, problems = await browser.open_console(chromium, served, 1280)
    await page.clock.install()
    await page.reload()
    await page.locator(".desk-grid").scroll_into_view_if_needed()  # ниже экрана блок не читается
    widget = page.get_by_role("region", name="Нагрузка сервера")
    await expect(widget).to_be_visible()
    seen = []
    page.on("request", lambda request: seen.append(request.url) if "/console/api/server-load?" in request.url else None)
    await page.evaluate("""() => {
        document.querySelector('#launcher').setAttribute('data-covered', '');
    }""")
    await page.clock.fast_forward(120_000)
    assert seen == []
    async with page.expect_response("**/api/server-load?period=day"):
        await page.evaluate("""() => {
            document.querySelector('#launcher').removeAttribute('data-covered');
        }""")
    assert len(seen) == 1
    assert not problems


@pytest.mark.asyncio
@pytest.mark.parametrize("arranged", [False, True], ids=["default", "saved-order"])
@pytest.mark.parametrize("width", [375, 900, 1199, 1280, 1440])
async def test_server_load_is_an_ordinary_small_tile(served, chromium, snapshot, monkeypatch, width, arranged):
    write_week()
    monkeypatch.setitem(browser.WIDTHS, width, 900)
    page, problems = await browser.open_console(chromium, served, width)
    if arranged:
        saved = {"desk": {"order": ["server-load", "desk-sla", "desk-metrics", "inbox-feed", "now"]}}
        await page.route("**/api/prefs", lambda route: route.fulfill(json={"prefs": saved}))
        await page.reload()
        await page.locator(".desk-grid.arranged").wait_for()
    await page.locator(".desk-grid").scroll_into_view_if_needed()  # ниже экрана блок не читается
    await page.locator(".server-load .sparkline").first.wait_for()
    load, sla, metrics, grid = await page.evaluate("""() => ['.server-load', '.desk-sla', '.desk-metrics', '.desk-grid']
        .map(name => document.querySelector(name).getBoundingClientRect().toJSON())""")  # one frame: the desk above still grows
    print(f"TILE {width} {arranged} load={load['width']:.0f} sla={sla['width']:.0f} grid={grid['width']:.0f} h={load['height']:.0f}")
    assert load["width"] == pytest.approx(sla["width"], abs=1)
    if width >= 900:
        assert load["width"] < grid["width"] / 2
    if width >= 1199:
        assert load["y"] == pytest.approx(sla["y"], abs=1)
        assert metrics["y"] == pytest.approx(sla["y"], abs=1)
    assert await page.evaluate("document.querySelector('#launcher').scrollWidth <= document.querySelector('#launcher').clientWidth")
    await page.locator(".desk-gantt").scroll_into_view_if_needed()
    await page.locator(".server-load").scroll_into_view_if_needed()
    await browser.shot(page, f"tile-{width}-{'saved' if arranged else 'default'}")
    assert not problems
    await page.context.close()
