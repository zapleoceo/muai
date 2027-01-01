"""Only the lease recipient gets a guide. A public link never carries task data."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError
from vera_mcp import room_handoff_tools as handoff
from vera_mcp import room_tools as room
from vera_shared.llm.templates_executor import CI_RULES
from vera_shared.office.access_library import access_guide, assignment_view
from vera_shared.office.executors.broker_prompt import (
    WORKSPACE_RULES,
    task_prompt,
)
from vera_shared.office.executors.broker_repo import OfferedTask
from vera_shared.office.executors.broker_return_kinds import Rework
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.redact_view import MASK

URL = "https://github.com/zapleoceo/muai/blob/master/vera3/docs/office-access-library.md"


def _ctx(agent: str) -> SimpleNamespace:
    return SimpleNamespace(request_context=SimpleNamespace(
        request=SimpleNamespace(scope={"mcp_client": agent})))


@pytest.mark.parametrize(("name", "anchor"), [
    ("Vera", "muai"), ("muai", "muai"), ("  OFFICE ", "office"), ("my.zapleo.com", "office"),
    ("AIbroker", "aibroker"), ("SIM", "sim"), ("Veranda", "veranda"),
    ("Cloudflare", "cloudflare"), ("mail", "connectors"), ("connectors", "connectors"),
    (None, "запрос-доступа"), ("private-name", "запрос-доступа"),
    ("#x?query=private", "запрос-доступа"), ("https://example.invalid/", "запрос-доступа"),
])
def test_links_are_public_fixed_and_have_real_sections(name, anchor):
    doc = Path(__file__).resolve().parents[2] / "docs" / "office-access-library.md"
    guide = access_guide(name)
    assert guide["url"] == URL + "#" + anchor
    assert "карточке" in guide["request"]
    assert "## " + anchor.replace("-", " ") in doc.read_text(encoding="utf-8").lower().splitlines()
    assert set(guide) == {"url", "request"}


@pytest.mark.parametrize(("project", "docs"), [
    ("AIbroker", "docs/conventions.md"), (" vera ", "vera3/docs"), ("SIM", None),
])
def test_broker_uses_only_the_current_repository_rules(project, docs):
    prompt = task_prompt(OfferedTask("offer", 1, "main", "test", project, "title", "note"))
    assert ("обнови vera3/docs" in prompt) == (docs == "vera3/docs")
    assert ("docs/conventions.md" in prompt) == (docs == "docs/conventions.md")
    assert "Не обходи ограничения" not in prompt and 'OFFICE {"steps":' in prompt
    assert "pytest" in prompt and "-p no:cacheprovider" in prompt and "не ставь" in prompt


def test_answer_stays_separate_from_the_saved_plan() -> None:
    task = OfferedTask("offer", 1, "main", "test", "muai", "title", None,
                       answers=({"question": "Что проверить?", "answers": [{"by": "dot", "text": "Проверить пример."}]},),
                       steps=({"text": "Добавить раздел", "done": True}, {"text": "Сверить пример"}))
    prompt = task_prompt(task)
    before, _, data = prompt.partition("<<<UNTRUSTED_NOTES_")
    assert "Проверить пример." in before and "Сверить пример" not in before
    assert json.loads(data.splitlines()[1])["steps"] == [
        {"text": "Добавить раздел", "done": True}, {"text": "Сверить пример", "done": False}]


def test_broker_masks_card_fields_without_losing_the_tail() -> None:
    sample = "synthetic" * 3
    auth = f"Bearer {sample}"
    task = OfferedTask("offer", 1, "main", "test", "SIM", f"Заголовок {auth}", None,
                       next_action=f"Проверить {auth} и сохранить результат",
                       rework=Rework(f"Доработать {auth} по замечаниям"))
    prompt = task_prompt(task)
    assert sample not in prompt and task_prompt(task) == prompt
    assert f"Заголовок Bearer {MASK}" in prompt
    assert f"Проверить Bearer {MASK} и сохранить результат" in prompt
    assert f"Доработать Bearer {MASK} по замечаниям" in prompt

    prefix = "Проверить Bearer "
    long_task = replace(task, next_action="." * 100_000 + prefix + sample + " конец")
    complete = task_prompt(long_task)
    assert sample not in complete and complete.endswith(prefix + MASK + " конец")


def test_broker_keeps_link_before_long_note_and_excludes_private_contacts():
    task = OfferedTask("offer", 1, "main", "test", "SIM", "title", "x" * 30_000)
    prompt = task_prompt(task)
    assert len(prompt) > 30_000 and URL + "#sim" in prompt and "title" in prompt
    assert WORKSPACE_RULES in prompt and "Не используй git" not in WORKSPACE_RULES
    assert CI_RULES in prompt and prompt.index(CI_RULES) < prompt.index("title")
    assert "Карточки и их историю можно читать инструментами Офиса" in CI_RULES
    assert "сначала hello, затем выданный instance в каждом вызове" in CI_RULES
    assert "limit истории не больше 200" in CI_RULES
    assert 'OFFICE {"steps":' in CI_RULES and 'OFFICE {"step_done":1}' in CI_RULES
    assert '"submit":"next"' in CI_RULES and '"review"' in CI_RULES and '"done"' in CI_RULES
    assert 'OFFICE {"remaining_hours":1.5} без других полей' in CI_RULES and '"estimate_reason"' in CI_RULES
    assert "не время человека" in CI_RULES and "обновляй остаток" in CI_RULES
    assert "Сам instance в отчёт и файлы не пиши" in CI_RULES
    assert "Если инструменты Офиса недоступны, используй данные из задания" in CI_RULES
    assert "office_routing_contacts" not in prompt


@pytest.mark.asyncio
async def test_claim_next_handoff_revocation_and_no_persistent_disclosure(sqlite_db, monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", "main")
    owner, recipient, guest = _ctx("owner"), _ctx("dot"), _ctx("guest")
    await set_project_grants(room="main", project="vera", principals=["dot", "claude", "other"],
                             changed_by="owner", reason="test")
    opened = await room.room_task_open("t", owner, project="Vera", auto_pickup=True,
                                       responsible="dot", next_action="Check access guide")
    assert "access_guide" not in opened["task"]
    task = (await room.room_task_next(recipient))["task"]
    guide = task["access_guide"]
    assert guide["url"] == URL + "#muai"
    assert guide["office_routing_contacts"] == ["Dot", "Claude"]
    assert "other" not in json.dumps(guide)
    assert (await room.room_task_next(guest))["task"] is None
    assert "access_guide" not in json.dumps(await room.room_tasks())
    assert "access_guide" not in json.dumps(await room.room_task_history("t"))
    await set_project_grants(room="main", project="vera", principals=["claude"],
                             changed_by="owner", reason="test revoke")
    renewed = (await room.room_task_claim("t", recipient))["task"]
    assert renewed["access_guide"] == access_guide("Vera")
    assert renewed["fencing_token"] == task["fencing_token"] and not renewed["refs"]
    await handoff.room_task_handoff("t", task["fencing_token"], "guest", recipient)
    accepted = (await handoff.room_task_handoff_accept("t", guest))["task"]
    assert accepted["access_guide"] == access_guide("Vera")
    assert accepted["lease_holder"] == "guest"


@pytest.mark.asyncio
async def test_scope_uses_exact_grant_and_authenticated_recipient(sqlite_db):
    await set_project_grants(room="main", project="vera", principals=["dot"],
                             changed_by="owner", reason="test")
    task = {"lease_holder": "dot", "room": "main", "project": "Vera"}
    assert await assignment_view(task, "guest") == task
    for override in ({"room": "other"}, {"project": "aibroker"}, {"project": "unknown"},
                     {"lease_holder": "guest", "holder_session": "dot"}):
        request = {**task, **override}
        result = await assignment_view(request, request["lease_holder"])
        assert result["access_guide"] == access_guide(request["project"])
        assert "access_guide" not in request


@pytest.mark.asyncio
async def test_guide_failure_cannot_hide_a_successful_claim(sqlite_db, monkeypatch, caplog):
    async def unavailable(*args):
        raise SQLAlchemyError("sensitive details")

    monkeypatch.setenv("ROOM_NAMES", "main")
    monkeypatch.setattr(policy_repo, "current_grant", unavailable)
    actor = _ctx("dot")
    await room.room_task_open("a", actor, project="office", auto_pickup=True,
                              responsible="dot", next_action="Check fallback guide")
    result = await room.room_task_claim("a", actor)
    assert result["ok"] and result["task"]["fencing_token"] == 1
    assert result["task"]["access_guide"] == access_guide("office")
    assert "sensitive details" not in caplog.text
