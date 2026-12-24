"""Одна подписка под двумя именами учётки (broker_quota): общие окна, общие резервы, неизвестный
отпечаток. Допуск на базе — test_office_broker_admission.py."""
from __future__ import annotations

from datetime import timedelta

import pytest
from test_office_broker_scale import (
    ALIAS,
    BIG,
    CODEX,
    MARK,
    NOW,
    OTHER,
    Member,
    _account,
    _calm,
    _iso,
    _member,
    _plan,
)
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow
from vera_shared.office.executors.broker_quota import (
    quota_key,
    quota_view,
    shares_quota,
)
from vera_shared.office.executors.broker_reservations import Load

HOST = _calm(**BIG)


def _pair(used: float = 60, second: float = 60, *, mark: str | None = MARK,
          ago: timedelta = -timedelta(minutes=5)) -> tuple[Member, Member]:
    return (_member(principal="broker-claude", account=_account(used)),
            _member(principal="broker-claude2", login=ALIAS, account=_account(
                second, account_id="claude-2", mark=mark, measured=ago)))


def test_two_names_of_one_subscription_share_reservations() -> None:
    pair = first, second = _pair()
    assert quota_key(first) == quota_key(second) == ("claude", MARK)
    held = Load(held=("broker-claude", "broker-claude2"))  # записаны только на исполнителей
    for me in pair:
        assert _plan(me, pair, host=HOST).new == 3
        assert _plan(me, pair, host=HOST, load=held).new == 1
    ended = Load(finished=(("broker-claude", NOW - timedelta(minutes=1)),))
    assert _plan(second, pair, host=HOST, load=ended).new == 2
    first.active = 2
    assert _plan(second, pair, host=HOST).new == 1


@pytest.mark.parametrize(("used", "new"), [(60, 1), (60.1, 0)])
def test_ten_percent_stays_after_the_reservations_of_all_names_and_the_run(used, new) -> None:
    pair = _pair(used, used)
    held = Load(held=("broker-claude", "broker-claude2"))
    assert [_plan(me, pair, host=HOST, load=held).new for me in pair] == [new, new]


def test_the_strictest_valid_measurement_of_all_names_counts() -> None:
    for pair in (_pair(80, 30, ago=-timedelta(minutes=1)), _pair(30, 80, ago=-timedelta(minutes=8))):
        for me in pair:
            view = quota_view(me, pair, NOW)
            assert (view.state, view.used["5h"]) == ("ok", 80.0)
            assert "claude-2, owner" in view.reason and MARK not in view.reason
    stale = _pair(30, 80, ago=-timedelta(hours=1))
    assert quota_view(stale[0], stale, NOW).used["5h"] == 30
    stale[0].last_account = BrokerAccount("owner", "Max", (), "provider_no_data", fingerprint=MARK)
    assert quota_view(stale[0], stale, NOW).state == "stale"


def test_a_window_reset_since_is_taken_from_the_other_name() -> None:
    first, second = _pair(95, 5, ago=-timedelta(minutes=1))
    week = BrokerQuotaWindow("week", 10.0, _iso(timedelta(days=3)), _iso(-timedelta(minutes=5)))
    first.last_account = BrokerAccount("owner", "Max", (week,), fingerprint=MARK)
    assert quota_view(first, (first, second), NOW).used == {"5h": 5.0, "week": 10.0}


def test_independent_subscriptions_do_not_share() -> None:
    pair = first, second = _pair(60, 20, mark=OTHER)
    held = Load(held=("broker-claude",) * 2)
    assert _plan(first, pair, host=HOST, load=held).new == 1
    assert _plan(second, pair, host=HOST, load=held).new == 7
    assert quota_view(second, pair, NOW).used["5h"] == 20


def test_a_name_without_a_fingerprint_starts_nothing_and_holds_places_of_its_provider() -> None:
    pair = first, second = _pair(60, 20, mark=None)
    codex = _member(principal="broker-codex", login=CODEX, account=_account(60, mark=OTHER))
    everyone = [*pair, codex]
    plan = _plan(second, everyone, host=HOST)
    assert (plan.new, plan.known) == (0, False)
    assert any("не опознана" in reason for reason in plan.reasons)
    held = Load(held=("broker-claude2",))
    assert _plan(first, everyone, host=HOST, load=held).new == 2
    assert _plan(codex, everyone, host=HOST, load=held).new == 3


def test_the_same_name_at_two_providers_is_two_subscriptions() -> None:
    claude = _member(account=_account(60))
    codex = _member(principal="broker-codex", login=CODEX, account=_account(60))  # тот же отпечаток
    assert not shares_quota(claude, codex) and quota_key(claude) != quota_key(codex)
    held = Load(held=("broker-claude",) * 2)
    assert _plan(claude, [claude, codex], host=HOST, load=held).new == 1
    assert _plan(codex, [claude, codex], host=HOST, load=held).new == 3


def test_one_name_with_two_fingerprints_shares_until_both_answers_are_new() -> None:
    old, new = _member(principal="broker-a"), _member(principal="broker-b",
                                                      account=_account(60, mark=OTHER))
    assert shares_quota(old, new)
    assert _plan(new, [old, new], host=HOST, load=Load(held=("broker-a",))).new == 2
