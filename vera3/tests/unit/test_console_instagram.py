"""Console login authorization, credential handling and safe errors."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from console_kit import BASE, client, console_app
from dashboard.console import instagram
from vera_shared.hub.repo_upstreams import list_upstreams
from vera_shared.instagram import repo

PATH = "/console/api/connectors/instagram"
pytestmark = pytest.mark.asyncio


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("CONSOLE_BASE_URL", BASE)
    return console_app()


async def test_login_is_owner_only_and_requires_same_origin(app, monkeypatch, sqlite_db):
    call = AsyncMock(return_value={"state": "connected", "linked": True})
    monkeypatch.setattr(instagram.service, "run", call)
    body = {"username": "owner", "password": "private-password", "code": "123456"}
    async with client(app, signed_in=False) as http:
        assert (await http.post(PATH + "/login", json=body)).status_code == 401
    async with client(app) as http:
        assert (
            await http.post(
                PATH + "/login", json=body, headers={"origin": "https://other.invalid"}
            )
        ).status_code == 403
        assert not await list_upstreams()
        response = await http.post(PATH + "/login", json=body)
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        assert "private-password" not in response.text
    call.assert_awaited_once_with("login", body)
    assert [(row.project, row.slug) for row in await list_upstreams()] == [("vera", "instagram")]


@pytest.mark.parametrize("state", ["challenge", "two_factor", "expired", "error", "new"])
async def test_unfinished_login_never_registers_connector(app, monkeypatch, state):
    call = AsyncMock(return_value={"state": state, "linked": False})
    ensure = AsyncMock()
    monkeypatch.setattr(instagram.service, "run", call)
    monkeypatch.setattr(repo, "ensure_connector", ensure)
    async with client(app) as http:
        response = await http.post(PATH + "/login", json={"username": "owner", "password": "x"})
        assert response.json()["state"] == state
    ensure.assert_not_awaited()


async def test_registration_failure_keeps_successful_login_and_hides_details(app, monkeypatch):
    call = AsyncMock(return_value={"state": "connected", "linked": True})
    monkeypatch.setattr(instagram.service, "run", call)
    monkeypatch.setattr(repo, "ensure_connector", AsyncMock(side_effect=RuntimeError("private-db")))
    async with client(app) as http:
        response = await http.post(PATH + "/login", json={"username": "owner", "password": "x"})
        assert response.status_code == 200 and response.json()["linked"] is True
        assert "Хабе" in response.json()["hint"] and "private-" not in response.text
    call.assert_awaited_once()


async def test_get_status_needs_no_origin_and_cannot_return_settings(app, monkeypatch):
    call = AsyncMock(return_value={"state": "new", "linked": False, "hint": ""})
    monkeypatch.setattr(instagram.service, "run", call)
    async with client(app) as http:
        del http.headers["origin"]
        response = await http.get(PATH)
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        assert response.json() == {"state": "new", "linked": False, "hint": ""}


async def test_missing_worker_only_degrades_status(app, monkeypatch):
    start = AsyncMock(side_effect=FileNotFoundError("private-path"))
    monkeypatch.setattr(instagram.service.asyncio, "create_subprocess_exec", start)
    async with client(app) as http:
        response = await http.get(PATH)
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.json() == {
            "state": "unavailable",
            "linked": None,
            "hint": "Статус Instagram недоступен.",
        }
        start.assert_awaited_once()
        response = await http.post(PATH + "/disconnect")
        assert response.status_code == 503
        assert "private-" not in response.text


@pytest.mark.parametrize(
    "body",
    [
        {"password": "private-password"},
        {
            "username": "owner",
            "password": "private-password",
            "unexpected": "private-session",
        },
        {"username": "owner", "password": {"secret": "private-password"}},
        {"username": "", "password": "private-password"},
    ],
)
async def test_validation_never_echoes_credentials(app, monkeypatch, body):
    call = AsyncMock()
    monkeypatch.setattr(instagram.service, "run", call)
    async with client(app) as http:
        response = await http.post(PATH + "/login", json=body)
        assert response.status_code == 400
        assert "private-" not in response.text
    call.assert_not_awaited()


async def test_provider_failure_is_sanitized_and_disconnect_is_guarded(
    app, monkeypatch
):
    call = AsyncMock(side_effect=RuntimeError("private-password"))
    monkeypatch.setattr(instagram.service, "run", call)
    async with client(app) as http:
        response = await http.post(
            PATH + "/login", json={"username": "owner", "password": "private-password"}
        )
        assert response.status_code == 503
        assert "private-" not in response.text
        call.reset_mock()
        assert (
            await http.post(
                PATH + "/disconnect", headers={"origin": "https://other.invalid"}
            )
        ).status_code == 403
        call.assert_not_awaited()
