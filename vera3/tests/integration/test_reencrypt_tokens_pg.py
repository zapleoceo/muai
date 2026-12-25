"""Смена ключа хранения на Postgres: первый ключ, следующий ключ, обрыв, запись службы под замком."""
from __future__ import annotations

import asyncio
import os

import pytest
import pytest_asyncio
from reencrypt_kit import KEPT, KEY_1, KEY_2, keys, readable, seed, stored, untouched
from vera_shared import crypto
from vera_shared.db.models_sources import SlackAuthRow

import reencrypt_tokens as script  # isort: skip

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://vera:test@localhost:5433/vera_test")

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION_TESTS"), reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL")]


@pytest_asyncio.fixture
async def pg_db(monkeypatch, pg_schema_reset):
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    import vera_shared.db.engine as engine_mod
    from vera_shared.db.engine import close_engine, get_session, init_engine

    if engine_mod._engine is not None:
        await close_engine()
    engine = await init_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    yield get_session
    await close_engine()


async def test_two_key_changes_with_a_stop_between(pg_db, tmp_path, monkeypatch) -> None:
    keys(monkeypatch)
    await seed(tmp_path)
    keys(monkeypatch, KEY_1)
    assert await script.run(True, tmp_path) == 0
    # прежний TOKEN_SECRET больше не нужен
    keys(monkeypatch, KEY_2, KEY_1, token_secret="another-synthetic-secret")
    encrypt, calls = crypto.encrypt, []

    def failing(plain: str) -> str:
        calls.append(plain)
        if len(calls) == 4:
            raise RuntimeError("stop")
        return encrypt(plain)

    with monkeypatch.context() as patch:
        patch.setattr(crypto, "encrypt", failing)
        with pytest.raises(RuntimeError):
            await script.run(True, tmp_path)
    assert await readable(tmp_path) and {v[:7] for v in await stored(tmp_path)} == {"enc2:1:", "enc2:2:"}
    assert await script.run(True, tmp_path) == 0
    keys(monkeypatch, KEY_2, token_secret="another-synthetic-secret")
    assert await readable(tmp_path) and {v[:7] for v in await stored(tmp_path)} == {"enc2:2:"}
    assert await untouched() == KEPT


async def test_a_token_saved_meanwhile_is_not_lost(pg_db, tmp_path, monkeypatch) -> None:
    keys(monkeypatch)
    await seed(tmp_path)
    async with pg_db() as s:
        (await s.get(SlackAuthRow, 1)).token_enc = crypto.encrypt("slack-newer")
        await s.flush()
        keys(monkeypatch, KEY_1)
        task = asyncio.create_task(script.run(True, tmp_path))
        done, _ = await asyncio.wait({task}, timeout=1)
        assert not done
        await s.commit()
    assert await task == 0
    async with pg_db() as s:
        value = (await s.get(SlackAuthRow, 1)).token_enc
    assert value.startswith("enc2:1:") and crypto.decrypt(value) == "slack-newer"
