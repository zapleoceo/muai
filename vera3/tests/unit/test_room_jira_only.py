"""IT STEP ведётся только в Jira: Офис не заводит новые карточки, старые живут как раньше."""
from __future__ import annotations

import inspect

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select
from vera_mcp.tool_errors import ROOM_REFUSALS, room_refusal_text, room_refusals
from vera_shared.db.engine import get_session
from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import task_intake
from vera_shared.office.acl import OfficePrincipal
from vera_shared.room import task_cancel, task_metadata, tasks
from vera_shared.room.jira_only import JIRA_ONLY_TEXT, JiraOnly, is_jira_only

ROOM = "jira-test"
TEXT = "Задачи IT STEP ведутся только в Jira. Работай по карточке Jira, в Офисе её не заводи"


@pytest.mark.parametrize("project", [
    "itstep", "ITSTEP", "It Step", "it-step", "IT-STEP", "SinOS", "sintos", "SintOS",
    "Sintegrum", "SINHRM", " sinos "])
def test_it_step_projects_any_case(project):
    assert is_jira_only(project=project)


@pytest.mark.parametrize("task_id", [
    "sinos-1", "SinOS-12", "sintos-3", "Sintegrum-77", "itstep-9", "ITSTEP-crm"])
def test_it_step_task_id_prefixes(task_id):
    assert is_jira_only(project="Vera", task_id=task_id)


@pytest.mark.parametrize(("project", "task_id"), [
    ("Vera", "LAM-315"), ("LAM", "LAM-315"), (None, "LAM-315"), ("Vera", "vera-itstep-crm"),
    ("Veranda", "sinosx-1"), ("SIM", "ci-sim-pr7-1"), (None, None), ("Sintegrum2", "T-1")])
def test_ordinary_projects_and_lam_315_pass(project, task_id):
    assert not is_jira_only(project, task_id)


def test_refusal_text_and_mcp_code():
    exc = JiraOnly()
    assert isinstance(exc, ValueError) and str(exc) == TEXT == JIRA_ONLY_TEXT
    assert (JiraOnly, "jira_only") in ROOM_REFUSALS
    assert room_refusal_text(exc) == f"jira_only: {TEXT}"


@pytest.mark.asyncio
async def test_mcp_wrapper_returns_jira_only_code():
    async def tool() -> None:
        raise JiraOnly()

    with pytest.raises(ToolError, match=f"^jira_only: {TEXT}$"):
        await room_refusals(tool)()


async def _card(task_id: str) -> RoomTaskRow | None:
    async with get_session() as s:
        return await s.get(RoomTaskRow, (ROOM, task_id))


async def _cards() -> int:
    async with get_session() as s:
        return await s.scalar(select(func.count()).select_from(RoomTaskRow))


async def _legacy(task_id: str, project: str = "SinOS") -> None:
    """Карточка IT STEP, заведённая до правила: пишем строку напрямую."""
    async with get_session() as s:
        s.add(RoomTaskRow(room=ROOM, task_id=task_id, title="старая карточка IT STEP",
                          created_by="claude", status="open", fencing_token=0, paths=[],
                          project=project))


@pytest.mark.asyncio
@pytest.mark.parametrize(("project", "task_id"), [
    ("SinOS", "T-100"), ("it step", "T-101"), ("Vera", "sintegrum-5"), (None, "itstep-1")])
async def test_open_refuses_new_it_step_card(sqlite_db, project, task_id):
    with pytest.raises(JiraOnly, match=TEXT):
        await tasks.open_task(room=ROOM, task_id=task_id, agent="claude", title="x",
                              paths=None, project=project)
    assert await _card(task_id) is None


@pytest.mark.asyncio
async def test_open_keeps_ordinary_and_lam_315(sqlite_db):
    task, created = await tasks.open_task(room=ROOM, task_id="LAM-315", agent="claude",
                                          title="IT STEP CRM в хабе", paths=None,
                                          project="Vera")
    assert created and task["project"] == "Vera"
    _, created = await tasks.open_task(room=ROOM, task_id="T-200", agent="claude",
                                       title="Sintegrum: обзор", paths=None, project="SIM")
    assert created


@pytest.mark.asyncio
async def test_claim_refuses_to_create_it_step_card(sqlite_db):
    before = await _cards()
    for task_id in ("sinos-42", "SINTOS-1", "itstep-crm"):
        with pytest.raises(JiraOnly, match=TEXT):
            await tasks.claim(room=ROOM, task_id=task_id, agent="claude", lease_seconds=900)
    assert await _cards() == before


@pytest.mark.asyncio
async def test_claim_creates_lam_315(sqlite_db):
    held = await tasks.claim(room=ROOM, task_id="LAM-315", agent="claude", lease_seconds=900)
    assert held["status"] == "in_progress" and held["fencing_token"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["ItStep", "sinhrm", "SintOS"])
async def test_update_refuses_move_into_it_step(sqlite_db, project):
    await tasks.open_task(room=ROOM, task_id="T-300", agent="claude", title="x",
                          paths=None, project="Vera")
    held = await tasks.claim(room=ROOM, task_id="T-300", agent="claude", lease_seconds=900)
    with pytest.raises(JiraOnly, match=TEXT):
        await tasks.update(room=ROOM, task_id="T-300", agent="claude",
                           fencing_token=held["fencing_token"], project=project)
    assert (await _card("T-300")).project == "Vera"
    moved = await tasks.update(room=ROOM, task_id="T-300", agent="claude",
                               fencing_token=held["fencing_token"], project="SIM")
    assert moved["project"] == "SIM"


def test_metadata_correct_cannot_change_project():
    """metadata_correct правит только responsible/next_action: проекта в контракте нет.
    Если его добавят, проверка JiraOnly должна появиться вместе с ним."""
    assert "project" not in inspect.signature(task_metadata.correct_metadata).parameters


@pytest.mark.asyncio
async def test_legacy_it_step_card_reads_claims_and_closes(sqlite_db):
    await _legacy("sinos-7")
    task, created = await tasks.open_task(room=ROOM, task_id="sinos-7", agent="claude",
                                          title=None, paths=None, project="SinOS")
    assert not created and task["project"] == "SinOS"
    held = await tasks.claim(room=ROOM, task_id="sinos-7", agent="claude", lease_seconds=900)
    token = held["fencing_token"]
    # проект старой карточки остаётся в IT STEP — это не перенос в IT STEP
    await tasks.update(room=ROOM, task_id="sinos-7", agent="claude", fencing_token=token,
                       note="закрываю: ведётся в Jira", project="sinos")
    done = await tasks.release(room=ROOM, task_id="sinos-7", agent="claude",
                               fencing_token=token, status="done")
    assert done["status"] == "done"


@pytest.mark.asyncio
async def test_legacy_it_step_card_can_be_cancelled(sqlite_db):
    await _legacy("T-400", project="Sintegrum")
    cancelled = await task_cancel.cancel(room=ROOM, task_id="T-400", agent="claude",
                                         fencing_token=0, reason="ведётся в Jira")
    assert cancelled["status"] == "cancelled"


@pytest.fixture
def _intake_env(monkeypatch, sqlite_db):
    monkeypatch.setenv("ROOM_NAMES", ROOM)
    monkeypatch.setenv("OFFICE_ROOM", ROOM)
    return sqlite_db


@pytest.mark.asyncio
@pytest.mark.parametrize(("project", "task_id"), [("Sintegrum", None), ("Vera", "sinos-55")])
async def test_intake_skips_it_step_without_card_or_error(_intake_env, project, task_id):
    principal = OfficePrincipal(name="office_dashboard", project=project)
    made = await task_intake.submit(principal, key="it-step-1", title="Задача IT STEP",
                                    body="Сделать в SinOS", origin={"channel": "console"},
                                    result_recipient={"channel": "console"}, task_id=task_id)
    assert made == {"task_id": None, "client_task_id": "it-step-1", "status": "jira_only",
                    "revision": 0, "created": False}
    again = await task_intake.submit(principal, key="it-step-1", title="Задача IT STEP",
                                     body="Сделать в SinOS", origin={"channel": "console"},
                                     result_recipient={"channel": "console"}, task_id=task_id)
    assert again == made
    assert await _cards() == 0
    async with get_session() as s:
        assert await s.scalar(select(func.count()).select_from(RoomTaskOriginRow)) == 0


@pytest.mark.asyncio
async def test_intake_keeps_ordinary_project(_intake_env):
    principal = OfficePrincipal(name="office_dashboard", project="Vera")
    made = await task_intake.submit(principal, key="vera-1", title="IT STEP CRM в хабе",
                                    body="Проверить карточку хаба", origin={"channel": "console"},
                                    result_recipient={"channel": "console"})
    assert made["created"] and made["status"] == "open"
    assert (await _card(made["task_id"])).project == "Vera"
