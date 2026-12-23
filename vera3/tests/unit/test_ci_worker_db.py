"""Each xdist worker gets its own Postgres database, and nothing else changes."""
from __future__ import annotations

import ci_worker_db
import pytest
from ci_worker_db import OPT_IN, use_worker_database, worker_database_url

BASE = "postgresql+asyncpg://vera:test@localhost:5432/vera_test"


def test_worker_url_keeps_the_server_and_suffixes_the_database():
    assert worker_database_url(BASE, "gw2") == f"{BASE}_gw2"


@pytest.mark.parametrize("env", [
    {}, {"TEST_DATABASE_URL": BASE}, {"PYTEST_XDIST_WORKER": "gw0"},
])
def test_without_a_worker_or_a_database_nothing_changes(env):
    before = dict(env)
    use_worker_database(env)
    assert env == before


ALLOWED = {"PYTEST_XDIST_WORKER": "gw1", "TEST_DATABASE_URL": BASE, OPT_IN: "1"}


@pytest.fixture
def created(monkeypatch):
    names: list[str] = []

    async def fake(base, name):
        names.append(name)

    monkeypatch.setattr(ci_worker_db, "_ensure_database", fake)
    return names


def test_the_test_server_gets_a_database_per_worker(created):
    env = dict(ALLOWED)
    use_worker_database(env)
    assert created == ["vera_test_gw1"]
    assert env["TEST_DATABASE_URL"] == f"{BASE}_gw1"


@pytest.mark.parametrize("change", [
    {OPT_IN: ""},
    {"PYTEST_XDIST_WORKER": "master"},
    {"TEST_DATABASE_URL": BASE.replace("localhost", "db.example.com")},
    {"TEST_DATABASE_URL": BASE.replace("vera:", "admin:")},
    {"TEST_DATABASE_URL": BASE.replace("/vera_test", "/vera")},
    {"TEST_DATABASE_URL": f"{BASE}?host=db.example.com"},
])
def test_anything_else_is_refused_before_connecting(created, change):
    env = {**ALLOWED, **change}
    before = dict(env)
    with pytest.raises(RuntimeError):
        use_worker_database(env)
    assert created == [] and env == before
