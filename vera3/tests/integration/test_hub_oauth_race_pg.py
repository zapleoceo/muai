"""PostgreSQL: два процесса хаба с одним входом OAuth обновляют токен один раз."""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url
from vera_hub.upstreams import Registry
from vera_shared.db import models_console, models_hub  # noqa: F401
from vera_shared.db.engine import close_engine, init_engine
from vera_shared.hub.repo_oauth import open_grant, save_grant
from vera_shared.hub.repo_upstreams import list_upstreams, save_upstream
from vera_shared.hub.spec import UpstreamSpec

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unit"))
from hub_oauth_support import URL, FakeOAuth
from hub_support import HUB_KEY

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def database(pg_schema_reset, monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local PostgreSQL test database")
    assert make_url(url).host in ("localhost", "127.0.0.1")
    monkeypatch.setenv("HUB_SECRET_KEY", HUB_KEY)
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield
    await close_engine()


async def test_two_hubs_renew_the_token_once(database):
    fake = FakeOAuth()
    uid = await save_upstream(UpstreamSpec(project="vera", slug="cloudflare", url=URL, auth_kind="oauth"))
    assert await save_grant(uid, URL, fake.grant())
    hubs = [Registry(http=fake.client()) for _ in range(2)]
    ups = [await hub.find("vera", "cloudflare") for hub in hubs]
    fake.access, fake.token_delay = "expired", 0.2
    replies = await asyncio.gather(*(hub.call(up, "tools/list", {}) for hub, up in zip(hubs, ups, strict=True)))
    assert all(reply["tools"] for reply in replies) and len(fake.token_calls) == 1
    assert open_grant((await list_upstreams())[0].secret_enc)["refresh"] == fake.refresh
    for hub in hubs:
        await hub.close()
