"""Each xdist worker gets its own Postgres database, and nothing else changes."""
from __future__ import annotations

import pytest
from ci_worker_db import use_worker_database, worker_database_url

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
