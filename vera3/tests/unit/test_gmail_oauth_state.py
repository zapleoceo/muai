"""Signed state and PKCE cookie shared by the Gmail and Calendar consents, and the request log."""
from __future__ import annotations

import logging
import time

import pytest
from dashboard import app as dashboard_app
from dashboard import auth
from dashboard import google_consent as consent
from fastapi import HTTPException
from starlette.requests import Request

VERIFIER = "verifier"


def _request(state: str | None, *, verifier: str = VERIFIER, session: bool = True) -> Request:
    cookies = [f"{consent._cookie(consent.GMAIL)}={verifier}"] if verifier else []
    if session:
        cookies.append(f"{auth.COOKIE_NAME}={auth.issue_session()[0]}")
    query = _query(state)
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": query,
                    "headers": [(b"cookie", "; ".join(cookies).encode())]})


def _query(state: str | None) -> bytes:
    return b"" if state is None else b"state=" + state.encode()


def _state(kind: str = consent.GMAIL, age: int = 0, proof: str | None = None) -> str:
    return auth.sign(f"{kind}:{int(time.time()) - age}:3:12:{proof or consent.challenge(VERIFIER)}")


def test_state_carries_generation_and_mailbox():
    assert consent.read_consent(_request(_state()), consent.GMAIL) == consent.Consent(3, 12, VERIFIER)
    assert VERIFIER not in repr(consent.Consent(3, 12, VERIFIER))


@pytest.mark.parametrize(("state", "verifier"), [
    (lambda: None, VERIFIER), (lambda: "nodot", VERIFIER), (lambda: _state() + "0", VERIFIER),
    (lambda: _state(age=700), VERIFIER), (lambda: _state(age=-60), VERIFIER),
    (lambda: _state(kind=consent.CALENDAR), VERIFIER), (_state, ""), (_state, "other"),
    (lambda: auth.sign(f"session:{int(time.time())}"), VERIFIER),
])
def test_bad_state_is_refused(state, verifier):
    """The state is signed inside the test: its age must not depend on the length of the run."""
    assert consent.read_consent(_request(state(), verifier=verifier), consent.GMAIL) is None


def test_no_owner_session_is_401():
    with pytest.raises(HTTPException) as refused:
        consent.read_consent(_request(_state(), session=False), consent.GMAIL)
    assert refused.value.status_code == 401


def test_request_log_has_no_login_codes(caplog):
    assert dashboard_app.app
    log = logging.getLogger("uvicorn.access")
    line = '%s - "%s %s HTTP/%s" %d'
    with caplog.at_level(logging.INFO, logger=log.name):
        log.addHandler(caplog.handler)
        try:
            for path in ("/api/gmail/oauth/callback?state=st-secret&code=co-secret&scope=x",
                         "/dashboard-sso?code=co-secret&next=/", "/console/api/activity?period=day"):
                log.info(line, "127.0.0.1:1", "GET", path, "1.1", 200)
        finally:
            log.removeHandler(caplog.handler)
    assert "secret" not in caplog.text
    assert "GET /api/gmail/oauth/callback HTTP/1.1" in caplog.text and "activity?period=day" in caplog.text
