"""Ограничители E7 на SQLite: журнал «сработал бы», версии настроек, кто/почему, откат."""
from __future__ import annotations

import pytest
from vera_shared.db import models_office_guards  # noqa: F401
from vera_shared.office.policy import settings
from vera_shared.office.policy.action import GuardAction
from vera_shared.office.policy.catalog import GUARD_KEYS, UnknownGuard
from vera_shared.office.policy.service import InvalidAction, check_action, clean_facts
from vera_shared.office.policy.settings import (
    GuardVersionConflict,
    InvalidChange,
    guard_history,
    list_guard_hits,
    list_guards,
    rollback_guard,
    set_guard_mode,
)

pytestmark = pytest.mark.asyncio

PAY = GuardAction(kind="payment", actor="codex", room="main", task_id="t1",
                  facts={"amount": 10, "note": "token=sk-ant-api03-AAAAAAAAAAAAAAAAAAAA"})


async def test_all_guards_start_in_observe_version_1(sqlite_db):
    guards = await list_guards()
    assert [g["guard_key"] for g in guards] == list(GUARD_KEYS)
    assert {(g["mode"], g["version"], g["changed_by"]) for g in guards} == {
        ("observe", 1, "system")}
    assert (await guard_history("protected_branch"))[0]["version"] == 1


async def test_observe_allows_and_journals_would_block(sqlite_db):
    decision = await check_action(PAY)
    assert decision.allowed and decision.blocked_by == ()
    [hit] = await list_guard_hits("money_and_secrets")
    assert (hit["mode"], hit["would_block"], hit["actor"], hit["task_id"], hit["action"]) == (
        "observe", True, "codex", "t1", "payment")
    assert "sk-ant" not in str(hit["data"])
    assert await list_guard_hits("protected_branch") == []


async def test_enforce_blocks_and_off_stays_silent(sqlite_db):
    await set_guard_mode("money_and_secrets", "enforce", expected_version=1,
                         changed_by="owner", reason="наблюдал неделю")
    assert (await check_action(PAY)).blocked_by == ("money_and_secrets",)
    await set_guard_mode("money_and_secrets", "off", expected_version=2,
                         changed_by="owner", reason="мешает")
    assert (await check_action(PAY)).hits == ()
    assert [h["mode"] for h in await list_guard_hits()] == ["enforce"]


async def test_quiet_action_writes_nothing(sqlite_db):
    decision = await check_action(GuardAction(kind="deploy", actor="claude",
                                              facts={"project": "Vera"}))
    assert decision.allowed and decision.hits == ()
    assert await list_guard_hits() == []


async def test_owner_voice_message_is_never_journaled(sqlite_db):
    for key in GUARD_KEYS:
        await set_guard_mode(key, "enforce", expected_version=1, changed_by="owner",
                             reason="всё включить")
    msg = GuardAction(kind="send_message", actor="sim", as_owner=True,
                      facts={"trust_class": "external"})
    assert (await check_action(msg)).allowed
    assert await list_guard_hits() == []


async def test_version_conflict_and_who_why_history(sqlite_db):
    await set_guard_mode("protected_branch", "enforce", expected_version=1,
                         changed_by="owner", reason="включаю")
    with pytest.raises(GuardVersionConflict) as e:
        await set_guard_mode("protected_branch", "off", expected_version=1,
                             changed_by="owner", reason="вкладка устарела")
    assert e.value.current == 2
    [latest, first] = await guard_history("protected_branch")
    assert (latest["version"], latest["mode"], latest["prev_mode"], latest["changed_by"],
            latest["reason"]) == (2, "enforce", "observe", "owner", "включаю")
    assert first["mode"] == "observe"


async def test_rollback_is_a_new_version_pointing_to_the_old_one(sqlite_db):
    await set_guard_mode("protected_branch", "enforce", expected_version=1,
                         changed_by="owner", reason="включаю")
    view = await rollback_guard("protected_branch", 1, expected_version=2,
                                changed_by="owner", reason="откат: мешает мёржу")
    assert (view["mode"], view["version"]) == ("observe", 3)
    latest = (await guard_history("protected_branch"))[0]
    assert (latest["rollback_of"], latest["prev_mode"]) == (1, "enforce")
    with pytest.raises(InvalidChange):
        await rollback_guard("protected_branch", 9, expected_version=3,
                             changed_by="owner", reason="нет такой")


@pytest.mark.parametrize(("mode", "who", "why"), [
    ("loud", "owner", "x"), ("off", "", "x"), ("off", "owner", " "),
    ("off", "owner", "x" * (settings.MAX_REASON + 1))])
async def test_change_requires_valid_mode_actor_and_reason(sqlite_db, mode, who, why):
    with pytest.raises(InvalidChange):
        await set_guard_mode("protected_branch", mode, expected_version=1,
                             changed_by=who, reason=why)


async def test_existing_checks_cannot_be_switched(sqlite_db):
    for call in (set_guard_mode("auth", "off", expected_version=1, changed_by="owner",
                                reason="x"),
                 guard_history("acl"), list_guard_hits("fencing")):
        with pytest.raises(UnknownGuard):
            await call


async def test_unknown_action_and_bad_facts_are_rejected(sqlite_db):
    with pytest.raises(InvalidAction):
        await check_action(GuardAction(kind="launch_rockets", actor="claude"))
    with pytest.raises(InvalidAction):
        clean_facts({"nested": {"a": 1}})
    with pytest.raises(InvalidAction):
        clean_facts({str(i): i for i in range(30)})
    assert clean_facts({"x": None, "s": "ab " * 200}) == {"x": None, "s": ("ab " * 200)[:200]}
