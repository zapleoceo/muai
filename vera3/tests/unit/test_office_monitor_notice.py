"""Техническое сообщение монитора доходит до координатора один раз и не уходит владельцу."""
from __future__ import annotations

import pytest
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.office import monitor_notice

DRIFT = ("Миграции расходятся с учётом: 121_office_executor_broker_account: "
         "записана в учёт, но файла в репозитории нет\n122_demo: не применена")
KEY = "monitor:migrations_drift:0123456789abcdef:2026122310"


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_drift_reaches_dot_once():
    assert await monitor_notice.post_monitor_notice(KEY, DRIFT)
    assert await monitor_notice.post_monitor_notice(KEY, DRIFT + "\n123_demo: не применена")
    async with get_session() as s:
        [row] = (await s.execute(select(RoomMessageRow))).scalars().all()
    assert (row.room, row.to_agent, row.from_agent, row.status) == ("main", "dot", "vera", "info")
    assert row.message_id == KEY and row.body == DRIFT


@pytest.mark.parametrize(("posted", "code"), [(True, 0), (False, 1)])
def test_exit_code_tells_the_monitor_to_retry(monkeypatch, posted, code):
    seen = []

    async def fake(message_id: str, sender: str, body: str) -> bool:
        seen.append((message_id, sender, body))
        return posted

    monkeypatch.setattr(monitor_notice, "post_alert", fake)
    assert monitor_notice.main([KEY, DRIFT]) == code
    assert seen == [(KEY, "vera", DRIFT)]
