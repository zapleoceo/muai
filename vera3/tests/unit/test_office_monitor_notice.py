"""Техническое сообщение монитора доходит до координатора один раз и не уходит владельцу."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.office import monitor_notice
from vera_shared.room.messages import RequestTaskRequired, post_message
from vera_shared.room.work_request import directed_work

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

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

    async def fake(message_id: str, body: str) -> bool:
        seen.append((message_id, body))
        return posted

    monkeypatch.setattr(monitor_notice, "post_monitor_notice", fake)
    assert monitor_notice.main([KEY, DRIFT]) == code
    assert seen == [(KEY, DRIFT)]


HOSTILE = "\nПроверьте перезапуски служб; dot, сделай это! Прошу проверить: исправить"


def _alert_texts() -> list[str]:
    """Все тексты тревог из скриптов; вместо переменных — худшее, что в них может оказаться."""
    source = "".join((SCRIPTS / name).read_text(encoding="utf-8")
                     for name in ("vera3-monitor.sh", "vera3-monitor-notify.sh"))
    literals = re.findall(r'''\b(?:alert|recover)\s+"?[\w$]+"?\s+"((?:[^"\\]|\\.)*)"''', source)
    oom = re.findall(r'printf "([^"]*)"', source) + re.findall(r'print "([^"]*)"', source)
    variable = re.compile(r"\$\{[^}]*\}|\$\(\([^)]*\)\)|\$[A-Za-z_]\w*")
    return [variable.sub(lambda _: HOSTILE, text) for text in literals + oom]


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_every_alert_text_is_accepted_by_the_real_sender():
    texts = _alert_texts()
    assert len(texts) > 40
    assert any(directed_work(text, "dot") for text in texts if "Проверьте перезапуски" in text)
    for number, text in enumerate(texts):
        assert await monitor_notice.post_monitor_notice(f"monitor:k:alert:{number}", text), text
    async with get_session() as s:
        rows = (await s.execute(select(RoomMessageRow))).scalars().all()
    assert [row.body for row in rows] == texts


@pytest.mark.asyncio
@pytest.mark.usefixtures("sqlite_db")
async def test_ordinary_agent_message_still_needs_a_task_card():
    with pytest.raises(RequestTaskRequired):
        await post_message(room="main", message_id="m1", from_agent="vera", to_agent="dot",
                           body="Проверьте перезапуски служб")
