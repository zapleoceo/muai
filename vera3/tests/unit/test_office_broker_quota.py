"""Одна подписка под двумя именами учётки (broker_quota): общие окна, общие резервы, неизвестный
отпечаток. Допуск на базе — test_office_broker_admission.py."""
from __future__ import annotations

from datetime import timedelta

from test_office_broker_scale import (
    ALIAS,
    BIG,
    MARK,
    NOW,
    Member,
    _account,
    _calm,
    _iso,
    _member,
)
from vera_shared.db import engine
from vera_shared.office import file_barrier
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerQuotaWindow
from vera_shared.office.executors.broker_quota import (
    quota_view,
)
from vera_shared.office.executors.broker_reservations import ADMISSION_LOCK_KEY
from vera_shared.office.routing.policy_lock import POLICY_LOCK_KEY

HOST = _calm(**BIG)


def _pair(used: float = 60, second: float = 60, *, mark: str | None = MARK,
          ago: timedelta = -timedelta(minutes=5)) -> tuple[Member, Member]:
    return (_member(principal="broker-claude", account=_account(used)),
            _member(principal="broker-claude2", login=ALIAS, account=_account(
                second, account_id="claude-2", mark=mark, measured=ago)))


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


def test_an_old_answer_of_the_same_subscription_still_counts_as_its_measurement() -> None:
    pair = first, second = _pair(80, 30, ago=-timedelta(minutes=1))
    first.capacity_at = NOW - timedelta(minutes=5)
    assert quota_view(second, pair, NOW).used["5h"] == 80


def test_no_engine_is_left_for_the_next_file() -> None:
    """Допуск сам открывает базу. С оставленной пустой базой проверка входа в другом файле отвечала 503."""
    assert engine._engine is None


def test_the_office_locks_have_different_keys() -> None:
    """accept внутри допуска берёт блокировки файлов и политики в другой сессии БД."""
    assert len({ADMISSION_LOCK_KEY, file_barrier.LOCK_KEY, POLICY_LOCK_KEY}) == 3
