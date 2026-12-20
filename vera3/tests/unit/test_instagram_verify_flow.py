"""dashboard instagram_login /api/instagram/verify — flow survives a
failed attempt.

Regression: verify() used to unconditionally pop() the flow before
trying the code, so ANY failure (wrong code, or Instagram's own
feedback_required rate-limit — unrelated to the code itself) made the
immediate retry form always show "Флоу истёк" instead of the real
error, even though the form still pointed at that same flow_id."""
from __future__ import annotations

import base64
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("TOKEN_SECRET", base64.urlsafe_b64encode(b"0" * 32).decode())
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

from dashboard.app import app  # noqa: E402
from dashboard.auth import COOKIE_NAME  # noqa: E402
from dashboard.instagram_login import _flows  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from instagrapi.exceptions import FeedbackRequired, TwoFactorRequired  # noqa: E402

client = TestClient(app)
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}


def _owner_cookie() -> str:
    from dashboard.auth_routes import _set_session_cookie
    from starlette.responses import Response
    resp = Response()
    _set_session_cookie(resp)
    ch = resp.headers.get("set-cookie", "")
    return ch.split(";")[0].split("=", 1)[1] if "=" in ch else ""


def test_failed_verify_keeps_flow_alive_for_retry():
    # ts must be a fresh monotonic reading — _prune_flows() drops anything
    # older than _FLOW_TTL_S, and ts=0 is always "expired" (monotonic() is a
    # large uptime-based number), which would wrongly 400 before the handler
    # even reaches the flow.
    _flows["testflow"] = {"client": MagicMock(), "kind": "2fa",
                          "username": "u", "password": "p",
                          "ts": time.monotonic()}

    with patch("dashboard.instagram_login._run_in_thread",
               AsyncMock(side_effect=FeedbackRequired("private provider response"))):
        r = client.post("/api/instagram/verify",
                        data={"flow_id": "testflow", "code": "123456"},
                        cookies={COOKIE_NAME: _owner_cookie()}, headers=SAME_ORIGIN)

    assert r.status_code == 200
    assert "Попробуйте позже" in r.text
    assert "private provider response" not in r.text
    assert "testflow" in _flows            # flow must still be alive
    assert "testflow" in r.text            # retry form still points at it
    _flows.pop("testflow", None)


def test_successful_verify_removes_flow():
    fake_client = MagicMock()
    fake_client.user_id = 42
    _flows["testflow2"] = {"client": fake_client, "kind": "2fa",
                           "username": "u", "password": "p",
                           "ts": time.monotonic()}

    with patch("dashboard.instagram_login._run_in_thread", AsyncMock()), \
         patch("dashboard.instagram_login._save_session", AsyncMock()):
        r = client.post("/api/instagram/verify",
                        data={"flow_id": "testflow2", "code": "123456"},
                        cookies={COOKIE_NAME: _owner_cookie()}, headers=SAME_ORIGIN)

    assert r.status_code == 200
    assert "testflow2" not in _flows


def test_verify_unknown_flow_returns_400():
    r = client.post("/api/instagram/verify",
                    data={"flow_id": "does-not-exist", "code": "1"},
                    cookies={COOKIE_NAME: _owner_cookie()}, headers=SAME_ORIGIN)
    assert r.status_code == 400


def test_login_with_incomplete_provider_response_keeps_a_helpful_form(caplog):
    provider_error = "int() argument must be a string, not NoneType (private response)"
    with patch("instagrapi.Client", return_value=MagicMock()), \
         patch("dashboard.instagram_login._run_in_thread",
               AsyncMock(side_effect=TypeError(provider_error))), \
         patch("dashboard.instagram_login._save_session", AsyncMock()) as save:
        response = client.post("/api/instagram/start",
                               data={"username": "1234567890", "password": "fixture-password"},
                               cookies={COOKIE_NAME: _owner_cookie()}, headers=SAME_ORIGIN)
    assert response.status_code == 200
    assert "Попробуйте войти по имени пользователя" in response.text
    assert "код страны" in response.text
    assert provider_error not in response.text and provider_error not in caplog.text
    assert "1234567890" not in caplog.text
    save.assert_not_awaited()


def test_two_factor_login_keeps_the_existing_confirmation_step():
    before = set(_flows)
    with patch("instagrapi.Client", return_value=MagicMock()), \
         patch("dashboard.instagram_login._run_in_thread",
               AsyncMock(side_effect=TwoFactorRequired("requires verification"))) as run, \
         patch("dashboard.instagram_login._save_session", AsyncMock()) as save:
        response = client.post("/api/instagram/start",
                               data={"username": " @fixture ", "password": " fixture-password "},
                               cookies={COOKIE_NAME: _owner_cookie()}, headers=SAME_ORIGIN)
    assert response.status_code == 200
    assert 'action="/api/instagram/verify"' in response.text
    assert 'autocomplete="one-time-code"' in response.text
    assert "requires verification" not in response.text
    assert run.await_args.args[1:] == ("fixture", " fixture-password ")
    save.assert_not_awaited()
    for flow_id in set(_flows) - before:
        _flows.pop(flow_id)


def test_login_does_not_save_without_confirmed_account():
    fake_client = MagicMock()
    fake_client.user_id = None
    with patch("instagrapi.Client", return_value=fake_client), \
         patch("dashboard.instagram_login._run_in_thread", AsyncMock(return_value=True)), \
         patch("dashboard.instagram_login._save_session", AsyncMock()) as save:
        response = client.post("/api/instagram/start",
                               data={"username": "fixture", "password": "fixture-password"},
                               cookies={COOKIE_NAME: _owner_cookie()}, headers=SAME_ORIGIN)
    assert "Instagram не подтвердил подключение" in response.text
    save.assert_not_awaited()
