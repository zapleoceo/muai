"""Журнал запросов: у путей входа строка запроса не пишется никогда."""
from __future__ import annotations

import logging

import pytest
from dashboard.access_log import HideLoginCodes


def logged(path: str) -> str:
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:1", "GET", path, "1.1", 200), None)
    assert HideLoginCodes().filter(record) is True
    return record.getMessage()


@pytest.mark.parametrize("path", [
    "/login", "/api/tg_login", "/api/tg_login/", "/dashboard-sso", "/console-sso", "/console/login",
    "/console/dashboard-login", "/console/auth/tg", "/console/auth/callback", "/console/auth/other/deep",
])
def test_login_paths_are_logged_without_the_query(path):
    assert logged(f"{path}?id=1&auth_date=2&hash=secret") == f'127.0.0.1:1 - "GET {path} HTTP/1.1" 200'


@pytest.mark.parametrize("path", ["/api/gmail/oauth/callback?scope=x&code=secret", "/any?state=secret"])
def test_one_time_codes_are_cut_on_every_other_path(path):
    assert "secret" not in logged(path)


@pytest.mark.parametrize("path", ["/console/api/activity?period=day", "/console/api/author?id=7", "/healthz"])
def test_other_requests_keep_their_query(path):
    assert path in logged(path)
