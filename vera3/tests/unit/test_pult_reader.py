"""Служба чтений стола: те же ответы, что у Пульта, и ничего, кроме чтения."""
import re
from pathlib import Path

import pytest
from console_kit import client, console_app
from dashboard import reader
from dashboard.console import assignments

pytestmark = pytest.mark.asyncio
NGINX = Path(__file__).resolve().parents[2] / "infra/nginx/my.zapleo.com.conf"


async def test_nginx_sends_exactly_the_known_reads():
    listed = re.search(r"location ~ \^/api/\((.+)\)\$ \{", NGINX.read_text(encoding="utf-8")).group(1)
    assert {"/console/api/" + path for path in listed.split("|")} == set(reader.READS)


async def test_every_read_exists_and_still_needs_the_owner(sqlite_db):
    async with client(reader.app, signed_in=False) as c:
        for path in reader.READS:
            params = {"since": 0} if path.endswith("/changes") else {}
            assert (await c.get(path, params=params)).status_code == 401, path


async def test_answers_are_those_of_the_console(sqlite_db):
    async with client(reader.app) as c, client(console_app()) as pult:
        for path in ("/console/api/names", "/console/api/sla"):
            here, there = await c.get(path), await pult.get(path)
            assert here.status_code == there.status_code == 200
            assert here.json().keys() == there.json().keys()


async def test_nothing_else_is_served(sqlite_db):
    async with client(reader.app) as c:
        assert (await c.post(reader.READS[0])).status_code == 405
        for path in ("/console/api/stream", "/console/api/agents/assignments", "/console/", "/login"):
            assert (await c.get(path)).status_code == 404, path


async def test_paid_assignments_are_not_resumed_here(sqlite_db, monkeypatch):
    async def forbidden():
        raise AssertionError("второй процесс не продолжает поручения")

    monkeypatch.setattr(assignments, "recover", forbidden)
    monkeypatch.setattr(reader, "init_engine", lambda: _nothing())
    monkeypatch.setattr(reader, "close_engine", lambda: _nothing())
    async with reader.lifespan(reader.app):
        assert not assignments._tasks


async def _nothing() -> None:
    return None
