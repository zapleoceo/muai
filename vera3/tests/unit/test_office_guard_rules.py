"""Ограничители E7: каждое правило — тест «сработал бы» и тест «не сработал бы»; чистые функции."""
from __future__ import annotations

import re
from dataclasses import replace

import pytest
from vera_shared.office.policy.action import (
    ACTION_KINDS,
    Decision,
    GuardAction,
    GuardFacts,
    GuardHit,
    InvalidAction,
)
from vera_shared.office.policy.catalog import (
    ACTION_GUARD_KEYS,
    CATALOG,
    GUARD_KEYS,
    UnknownGuard,
    guard_spec,
)
from vera_shared.office.policy.evaluate import evaluate
from vera_shared.office.policy.rules import KIND_LABELS


def act(kind: str, **facts) -> GuardAction:
    return GuardAction(kind=kind, actor="claude", room="main", task_id="t1",
                       facts=GuardFacts.parse(facts))


FIRES = {
    "backup_before_delete": [act("db_delete"), act("db_drop", backup_age_s=90_000),
                             act("volume_delete")],
    "protected_branch": [act("git_push", branch="master", force=True),
                         act("branch_delete", branch="main")],
    "sim_live_call_deploy": [act("deploy", project="SIM", live_call=True),
                             act("deploy", project="sim", live_send=True)],
    "money_and_secrets": [act("secret_read"), act("credential_change")],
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
    "money_and_secrets": [act("deploy"), act("send_message"), act("payment")],
    "untrusted_source_effect": [act("deploy", trust_class="owner"),
                                act("deploy", trust_class="agent"), act("deploy")],
}


def test_every_catalog_guard_has_fire_and_quiet_cases():
    assert set(FIRES) == set(QUIET) == set(ACTION_GUARD_KEYS)
    assert len(GUARD_KEYS) == len(set(GUARD_KEYS)) == len(CATALOG)


def test_server_side_guard_never_judges_an_executor_action():
    server = [spec for spec in CATALOG if spec.server_side]
    assert [spec.key for spec in server] == ["task_janitor"]
    every = [a for acts in FIRES.values() for a in acts]
    modes = {spec.key: "enforce" for spec in CATALOG}
    assert all(spec.check(a) is None for spec in server for a in every)
    assert all("task_janitor" not in evaluate(a, modes).blocked_by for a in every)


@pytest.mark.parametrize(("key", "action"),
                         [(k, a) for k, acts in FIRES.items() for a in acts])
def test_guard_would_fire(key, action):
    assert guard_spec(key).check(action)


@pytest.mark.parametrize(("key", "action"),
                         [(k, a) for k, acts in QUIET.items() for a in acts])
def test_guard_stays_quiet(key, action):
    assert guard_spec(key).check(action) is None


def test_backup_rule_reports_age():
    assert "25 ч" in guard_spec("backup_before_delete").check(
        act("db_delete", backup_age_s=90_000))


@pytest.mark.parametrize("facts", [
    {"amount": 10}, {"branch": {"x": 1}}, {"branch": "a b"}, {"force": "yes"},
    {"backup_age_s": True}, {"backup_age_s": -1}, {"backup_age_s": "fresh"},
    {"trust_class": "partner"}, {"project": "x" * 101},
])
def test_facts_are_typed_and_closed(facts):
    """Dot #8691: в журнал — только типизированные признаки, без произвольных полей."""
    with pytest.raises(InvalidAction):
        GuardFacts.parse(facts)


def test_journal_keeps_only_set_typed_facts():
    assert GuardFacts.parse({"branch": "master", "force": True}).journal() == {
        "branch": "master", "force": True}


def test_unknown_kind_and_as_owner_outside_messages_are_refused():
    with pytest.raises(InvalidAction):
        GuardAction(kind="launch_rockets", actor="claude")
    with pytest.raises(InvalidAction):  # Dot #8687: исключение СимДимы — только отправка
        GuardAction(kind="deploy", actor="sim", as_owner=True)


def test_unknown_key_is_not_switchable():
    with pytest.raises(UnknownGuard):
        guard_spec("auth")


def test_catalog_has_no_auth_acl_or_owner_message_guards():
    """baseline п. 7: auth/ACL/прод-проверки и сообщения от имени Димы — вне каталога."""
    banned = ("auth", "acl", "owner", "as_owner", "webhook", "fencing", "lease")
    assert not [k for k in GUARD_KEYS if any(b in k for b in banned)]


def test_no_action_guard_is_enforceable_without_a_trusted_adapter():
    """enforce есть только у серверного прохода: его «действие» совершает сам сервер."""
    assert [g.key for g in CATALOG if g.enforceable] == ["task_janitor"]
    assert all(g.server_side for g in CATALOG if g.enforceable)


def test_new_guard_without_mode_row_is_observe():
    decision = evaluate(act("secret_read"), {})
    assert decision == Decision(True, (GuardHit("money_and_secrets", "observe",
                                                "чтение секрета — только руками владельца"),))


def test_enforce_row_without_trusted_adapter_still_only_observes():
    """Режим enforce, записанный в БД в обход настроек, не превращает вопрос в запрет."""
    decision = evaluate(act("secret_read"), {"money_and_secrets": "enforce"})
    assert decision.allowed and [h.mode for h in decision.hits] == ["observe"]


def test_enforce_blocks_only_on_an_enforceable_guard():
    spec = replace(guard_spec("money_and_secrets"), enforceable=True)
    blocked = evaluate(act("secret_read"), {"money_and_secrets": "enforce"}, (spec,))
    assert not blocked.allowed and blocked.blocked_by == ("money_and_secrets",)


def test_off_skips_the_rule_entirely():
    assert evaluate(act("secret_read"), {"money_and_secrets": "off"}) == Decision(True, ())


def test_owner_voice_message_is_never_limited():
    enforceable = tuple(replace(g, enforceable=True) for g in CATALOG)
    msg = GuardAction(kind="send_message", actor="sim", as_owner=True,
                      facts=GuardFacts(trust_class="external"))
    assert evaluate(msg, dict.fromkeys(GUARD_KEYS, "enforce"), enforceable) == Decision(True)


@pytest.mark.parametrize(("key", "action"),
                         [(k, a) for k, acts in FIRES.items() for a in acts])
def test_reason_is_short_russian_for_the_owner(key, action):
    reason = guard_spec(key).check(action)
    assert reason and len(reason) <= 60
    assert re.search("[а-яё]", reason, re.I)
    assert action.kind not in reason


def test_every_action_kind_has_a_russian_label():
    assert set(KIND_LABELS) == set(ACTION_KINDS)


@pytest.mark.parametrize(("action", "reason"), [
    (act("db_drop", backup_age_s=90_000), "бэкапу 25 ч — старше суток"),
    (act("db_delete"), "бэкап не подтверждён"),
    (act("db_delete", backup_age_s=24 * 3600 + 1), "бэкап старше суток"),
    (act("db_delete", backup_age_s=25 * 3600 - 1), "бэкап старше суток"),
    (act("git_push", branch="master", force=True), "force-push в master"),
    (act("deploy", trust_class="external"), "выкат по задаче из внешнего источника"),
    (act("deploy", project="sim", live_send=True), "выкат SIM во время отправки"),
])
def test_reason_wording(action, reason):
    assert reason in [h.reason for h in evaluate(action, {}).hits]
