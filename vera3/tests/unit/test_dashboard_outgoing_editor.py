"""Only messages written for the owner receive the editor's style and link rendering."""
from __future__ import annotations

from html import escape
from unittest.mock import AsyncMock

import pytest
from bot_telegram import office_questions as bot
from dashboard.console import employee_tasks, pm_owner_text, pm_role, pm_server_role
from dashboard.console.department import role_worker, roles
from test_pm_blocks import engine
from test_pm_owner_text import BOT, OWNER, _asked, _json, _of
from test_pm_server_role import _finish, _run
from vera_shared import outgoing_editor
from vera_shared.llm import agent_registry
from vera_shared.room import tasks
from vera_shared.room.office_notice import _report
from vera_shared.room.task_events import list_events
from vera_shared.voice_help.chat_echo import visible_text

__all__ = ["engine"]
pytestmark = pytest.mark.asyncio
LINK = "https://example.org/report?lang=ru&group=2"


async def test_dashboard_saves_words_and_target_once(sqlite_db, monkeypatch):
    execute = AsyncMock(return_value=f'Отчёт готов. <a href="{LINK}">Проверить остаток</a>')
    monkeypatch.setattr(employee_tasks, "_execute", execute)
    reply = await employee_tasks.assign_employee(employee_tasks.Assignment(role="secretary", task="Напиши отчёт"))
    assert reply["result"] == f"Отчёт готов. [Проверить остаток]({LINK})"
    assert reply["result_parts"] == [("Отчёт готов. ", None), ("Проверить остаток", LINK)]
    execute.assert_awaited_once()
    translation = await employee_tasks.assign_employee(employee_tasks.Assignment(role="translator", task="Переведи"))
    assert translation["result"] == execute.return_value and translation["result_parts"] is None


async def test_pm_uses_saved_editor_only_for_owner_messages(sqlite_db, engine):  # noqa: F811
    question = "Нужно ли включать оповещения по выходным?"
    await _asked(engine, question)
    assert not await bot.send_next(AsyncMock(), OWNER, BOT)
    await pm_owner_text.intake()
    event, = _of(engine, pm_owner_text.TEXT)
    style = "Сначала укажи день недели."
    await agent_registry.save_prompt(outgoing_editor.AGENT, style, 0)
    request = await pm_owner_text.prepare(event)
    report = pm_role.block_request({}, "Нет данных", "", {}, {}, None)
    for step in (request, report):
        payload = await role_worker.payload(pm_server_role.ROLE, {"priority": "batch"}, step, "editor-test")
        system = payload["messages"][0]["content"]
        assert system.count(style) == 1 and outgoing_editor.STYLE not in system
        assert outgoing_editor.BOUNDARY in system and question not in system
        assert payload["labels"]["editor_version"] == "1"
    internal = pm_role.question_request({}, question, "", {}, {})
    payload = await role_worker.payload(pm_server_role.ROLE, {"priority": "batch"}, internal, "internal-test")
    assert "editor_version" not in payload["labels"]
    assert style not in payload["messages"][0]["content"]


async def test_report_is_prepared_before_recording_and_never_on_approval(sqlite_db, monkeypatch):
    result = f"Платёж не прошёл. См. [историю покупок]({LINK})."
    task = await tasks.claim(room="main", task_id="order", agent="dot", lease_seconds=90)
    await tasks.release(room="main", task_id="order", agent="dot", fencing_token=task["fencing_token"],
                        status="done", owner_result=result, note="Без изменений")
    async with sqlite_db() as db:
        closed, = await list_events(db, room="main", task_id="order", kinds=("done",))
    saved = closed["data"]["owner_result"]
    assert saved == result and closed["text"] == "Без изменений"
    monkeypatch.setattr(outgoing_editor, "prepare", lambda *args, **kwargs: pytest.fail("already saved"))
    assert _report(saved, saved) == "✅ " + result
    with pytest.raises(ValueError, match="exact owner_result"):
        _report(saved.replace("не ", ""), saved)


async def test_question_link_survives_pm_to_telegram_without_a_second_notice(sqlite_db, engine):  # noqa: F811
    await _asked(engine, "Когда отправить документ?", key="muai-report-20261231")
    send = AsyncMock(return_value=101)
    assert not await bot.send_next(send, OWNER, BOT)
    await pm_owner_text.intake()
    event, = _of(engine, pm_owner_text.TEXT)
    bad = await _run(event, _json("Документ", "Когда отправить [отчёт](javascript:void)?"))
    assert isinstance(bad, roles.Again)
    await _finish(await _run(event, _json("Документ", f"Когда отправить [отчёт]({LINK})?")))
    assert await bot.send_next(send, OWNER, BOT)
    assert not await bot.send_next(send, OWNER, BOT)
    send.assert_awaited_once()
    html, _ = send.await_args.args
    assert f'<a href="{escape(LINK)}">отчёт</a>' in html
    assert "Когда отправить отчёт?" in visible_text(html)
    assert "example.org" not in visible_text(html)
