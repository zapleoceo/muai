"""Glances → numeric snapshot → owner-only API → responsive desktop."""
from __future__ import annotations

import json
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


@pytest.mark.asyncio
async def test_only_owner_gets_numeric_load(sqlite_db, snapshot):
    snapshot.write_text(json.dumps({**METRICS, "internal": {"hostname": "private"}}))
    app = console_app()
    async with client(app, signed_in=False) as anon:
        assert (await anon.get(URL)).status_code == 401
    async with client(app) as owner:
        response = await owner.get(URL)
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        assert response.json() == {"enabled": True, "measured_at": int(snapshot.stat().st_mtime), "counters": METRICS}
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


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [375, 1280])
async def test_server_load_on_desktop(served, chromium, snapshot, width):
    page, problems = await browser.open_console(chromium, served, width)
    widget = page.get_by_role("region", name="Нагрузка сервера")
    await expect(widget.locator(".load-cores progress")).to_have_count(6)
    await expect(widget).to_contain_text("4 из 12 ГиБ")
    await expect(widget).to_contain_text("Чтение 2 КиБ/с · запись 0 Б/с")
    await expect(widget).to_contain_text("4 КиБ/с")
    assert await widget.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not problems
