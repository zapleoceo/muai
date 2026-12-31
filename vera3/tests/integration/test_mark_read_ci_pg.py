"""Номер прогона GitHub больше INTEGER: правило отметки находит свою попытку и на PostgreSQL."""
from __future__ import annotations

import os

import pytest
from ci_mail_kit import ci_env, ci_letter
from office_mail_fake import REPO, SHA, mail_meta
from vera_shared.db.engine import close_engine, get_session, init_engine
from vera_shared.db.models_office_mail import OfficeMailItemRow
from vera_shared.inbox.runtime_rapid.mark_read_ci import admitted

pytestmark = [
    pytest.mark.skipif(not os.environ.get("RUN_INTEGRATION_TESTS"),
                       reason="Set RUN_INTEGRATION_TESTS=1 + provide TEST_DATABASE_URL"),
    pytest.mark.asyncio,
]
RUN = 52_153_367_430
KEY = f"ci:{REPO}:{RUN}:1:{SHA}"


def letter(key=KEY):
    return ci_letter(content=mail_meta(RUN)[1], receipt__ci_key=key, receipt__decision="memory",
                     receipt__task_id=None, receipt__task_ids=[])


async def test_a_real_run_number_finds_its_own_attempt(monkeypatch, pg_schema_reset):
    url = os.environ["TEST_DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", url)
    ci_env(monkeypatch)
    await close_engine()
    engine = await init_engine(url)
    async with engine.begin() as conn:
        await pg_schema_reset(conn)
    try:
        async with get_session() as s:
            s.add(OfficeMailItemRow(key=KEY, kind="ci", decision="ignored",
                                    reason="branch_without_card", task_ids=[]))
            await s.commit()
        assert await admitted(*letter())  # only information: nothing for the owner to do
        assert not await admitted(*letter(), exact=True)
        assert not await admitted(*letter(f"ci:{REPO}:{RUN}:2:{SHA}"))
        assert not await admitted(*letter(f"ci:{REPO}:{RUN + 1}:1:{SHA}"))
    finally:
        await close_engine()
