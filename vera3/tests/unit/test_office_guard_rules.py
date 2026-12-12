"""Ограничители E7: каждое правило — тест «сработал бы» и тест «не сработал бы»; чистые функции."""
from __future__ import annotations

import pytest
from vera_shared.office.policy.action import Decision, GuardAction, GuardHit
from vera_shared.office.policy.catalog import (
    CATALOG,
    GUARD_KEYS,
    UnknownGuard,
    guard_spec,
)
from vera_shared.office.policy.evaluate import evaluate


def act(kind: str, **facts) -> GuardAction:
    return GuardAction(kind=kind, actor="claude", room="main", task_id="t1", facts=facts)


FIRES = {
    "backup_before_delete": [act("db_delete"), act("db_drop", backup_age_s=90_000),
                             act("volume_delete", backup_age_s="fresh")],
    "protected_branch": [act("git_push", branch="master", force=True),
                         act("branch_delete", branch="main")],
    "sim_live_call_deploy": [act("deploy", project="SIM", live_call=True),
                             act("deploy", project="sim", live_send=True)],
    "money_and_secrets": [act("payment"), act("secret_read"), act("credential_change")],
    "untrusted_source_effect": [act("deploy", trust_class="external"),
                                act("send_message", trust_class="external")],
}
QUIET = {
    "backup_before_delete": [act("db_delete", backup_age_s=60), act("deploy")],
    "protected_branch": [act("git_push", branch="master"), act("git_push", branch="feat/x",
                                                               force=True),
                         act("branch_delete", branch="feat/x")],
    "sim_live_call_deploy": [act("deploy", project="SIM"), act("deploy", project="Vera",
                                                               live_call=True),
                             act("git_push", project="SIM", live_call=True)],
    "money_and_secrets": [act("deploy"), act("send_message")],
    "untrusted_source_effect": [act("deploy", trust_class="owner"),
                                act("deploy", trust_class="agent"), act("deploy")],
}


def test_every_catalog_guard_has_fire_and_quiet_cases():
    assert set(FIRES) == set(QUIET) == set(GUARD_KEYS)
    assert len(GUARD_KEYS) == len(set(GUARD_KEYS))


@pytest.mark.parametrize(("key", "action"),
                         [(k, a) for k, acts in FIRES.items() for a in acts])
def test_guard_would_fire(key, action):
    assert guard_spec(key).check(action)


@pytest.mark.parametrize(("key", "action"),
                         [(k, a) for k, acts in QUIET.items() for a in acts])
def test_guard_stays_quiet(key, action):
    assert guard_spec(key).check(action) is None


def test_backup_rule_tolerates_bool_and_reports_age():
    assert "no backup" in guard_spec("backup_before_delete").check(
        act("db_delete", backup_age_s=True))
    assert "90000 s old" in guard_spec("backup_before_delete").check(
        act("db_delete", backup_age_s=90_000))


def test_unknown_key_is_not_switchable():
    with pytest.raises(UnknownGuard):
        guard_spec("auth")


def test_catalog_has_no_auth_acl_or_owner_message_guards():
    """baseline п. 7: auth/ACL/прод-проверки и сообщения от имени Димы — вне каталога."""
    banned = ("auth", "acl", "owner", "as_owner", "webhook", "fencing", "lease")
    assert not [k for k in GUARD_KEYS if any(b in k for b in banned)]


def test_new_guard_without_mode_row_is_observe_not_enforce():
    decision = evaluate(act("payment"), {})
    assert decision == Decision(True, (GuardHit("money_and_secrets", "observe",
                                                "payment needs the owner's own hands"),))


def test_observe_never_blocks_and_enforce_blocks():
    modes = dict.fromkeys(GUARD_KEYS, "observe")
    assert evaluate(act("payment"), modes).allowed
    modes["money_and_secrets"] = "enforce"
    blocked = evaluate(act("payment"), modes)
    assert not blocked.allowed and blocked.blocked_by == ("money_and_secrets",)


def test_off_skips_the_rule_entirely():
    assert evaluate(act("payment"), {"money_and_secrets": "off"}) == Decision(True, ())


def test_owner_voice_is_never_limited_in_any_mode():
    enforce = dict.fromkeys(GUARD_KEYS, "enforce")
    msg = GuardAction(kind="send_message", actor="sim", as_owner=True,
                      facts={"trust_class": "external"})
    assert evaluate(msg, enforce) == Decision(True, ())


def test_mixed_modes_report_all_hits_but_block_only_on_enforce():
    action = act("deploy", project="SIM", live_call=True, trust_class="external")
    decision = evaluate(action, {"sim_live_call_deploy": "observe",
                                 "untrusted_source_effect": "enforce"})
    assert [h.guard_key for h in decision.hits] == ["sim_live_call_deploy",
                                                     "untrusted_source_effect"]
    assert decision.blocked_by == ("untrusted_source_effect",)
    assert len(CATALOG) == 5
