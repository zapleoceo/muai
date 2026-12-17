"""Страница «Локации»: только владельцу, без внешних карт, вымышленные координаты."""
from __future__ import annotations

import base64
import os
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("TOKEN_SECRET", base64.urlsafe_b64encode(b"0" * 32).decode())
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytest  # noqa: E402
from dashboard import locations_repo  # noqa: E402
from dashboard.app import app  # noqa: E402
from dashboard.locations_view import locations_body, track_svg  # noqa: E402
from fastapi.responses import RedirectResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(app, follow_redirects=False)
T0 = datetime(2027, 1, 1, 10, 0)


def _dev(**kw):
    base = {"device_id": "phone", "kind": "owntracks", "label": None, "enabled": True,
            "revoked": False, "last": (T0, 10.0, 20.0, 12.0)}
    return base | kw


def test_page_requires_owner_session():
    r = client.get("/locations")
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_page_for_owner_renders_devices_without_external_requests():
    pts = [(T0, 10.0, 20.0), (T0, 10.1, 20.2)]
    with patch("dashboard.locations_routes.owner_or_redirect", return_value=None), \
            patch("dashboard.locations_routes.device_rows", AsyncMock(return_value=[_dev()])), \
            patch("dashboard.locations_routes.day_points", AsyncMock(return_value=pts)):
        r = client.get("/locations")
    assert r.status_code == 200 and "Локации" in r.text and "<polyline" in r.text
    assert "10.00000, 20.00000" in r.text and "±12 м" in r.text
    assert "tile." not in r.text and "openstreetmap" not in r.text.lower()


def test_redirect_for_anonymous_is_checked_before_any_data_read():
    denied = RedirectResponse("/login", status_code=303)
    rows = AsyncMock()
    with patch("dashboard.locations_routes.owner_or_redirect", return_value=denied), \
            patch("dashboard.locations_routes.device_rows", rows):
        assert client.get("/locations").status_code == 303
    rows.assert_not_awaited()


def test_empty_and_state_labels():
    assert "Устройств нет" in locations_body([], {})
    html = locations_body([_dev(enabled=False, last=None),
                           _dev(device_id="old", revoked=True, label="<b>Скутер</b>")], {})
    assert "выключено" in html and "отозвано" in html and "—" in html
    assert "<b>Скутер</b>" not in html and "&lt;b&gt;" in html


def test_track_svg_handles_empty_and_single_point():
    assert "точек нет" in track_svg([])
    assert "<circle" in track_svg([(T0, 10.0, 20.0)])


class _Ctx:
    def __init__(self, s):
        self._s = s

    async def __aenter__(self):
        return self._s

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_repo_reads_devices_and_day_points():
    dev = MagicMock(device_id="phone", kind="owntracks", label="Телефон", enabled=True, revoked_at=None)
    last = MagicMock(ts=T0, lat=10.0, lon=20.0, acc_m=None)
    s = MagicMock()
    s.execute = AsyncMock(side_effect=[
        MagicMock(scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[dev])))),
        MagicMock(scalar_one_or_none=MagicMock(return_value=last)),
        MagicMock(all=MagicMock(return_value=[(T0, 10.0, 20.0)])),
    ])
    with patch.object(locations_repo, "get_session", lambda: _Ctx(s)):
        rows = await locations_repo.device_rows()
        pts = await locations_repo.day_points("phone", T0)
    assert rows[0]["last"] == (T0, 10.0, 20.0, None) and rows[0]["label"] == "Телефон"
    assert pts == [(T0, 10.0, 20.0)]
