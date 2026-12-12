from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from vera_shared.office.ports.executor import NotAllowed
from vera_shared.office.registry.readiness import (
    Readiness,
    answer_probe,
    expire_readiness,
    issue_probe,
    reconnect,
    refresh_on_wait,
    self_report,
)

NOW = datetime(2026, 12, 12, tzinfo=UTC)
TTL = timedelta(seconds=90)
ONE = timedelta(seconds=1)


def issue(executor=Readiness("exec", 2), *, current_probe=None, now=NOW, probe_id="p1"):
    return issue_probe(
        executor,
        executor.epoch,
        probe_id=probe_id,
        server_challenge="sample challenge",
        now=now,
        ttl=TTL,
        current_probe=current_probe,
    )


def answer(executor, probe, *, answer="sample challenge", now=NOW, active="p1"):
    return answer_probe(
        executor,
        executor.epoch,
        probe,
        active_probe_id=active,
        answer=answer,
        now=now,
        ready_ttl=TTL,
    )


def test_correct_probe_is_separate_and_sets_ready_once():
    executor, probe, wire = issue()
    assert wire.probe_id == probe.probe_id
    assert not hasattr(wire, "task_id")
    assert probe.challenge_sha256 != wire.challenge
    result = answer(executor, probe)
    assert result.verdict.passed and result.verdict.status == "ready"
    assert result.probe.state == "passed"
    assert result.executor.ready_until == NOW + TTL
    replay = answer(result.executor, result.probe, now=NOW + ONE)
    assert not replay.verdict.passed and replay.executor == result.executor


def test_wrong_answer_consumes_probe_without_ready():
    executor, probe, _ = issue()
    result = answer(executor, probe, answer="other")
    assert not result.verdict.passed and result.probe.state == "failed"
    assert result.executor.status == "enrolling"
    assert not answer(result.executor, result.probe).verdict.passed
    _, next_probe, _ = issue(result.executor, current_probe=result.probe, probe_id="p2")
    assert next_probe.state == "sent"


def test_expired_probe_cannot_create_ready():
    executor, probe, _ = issue()
    result = answer(executor, probe, now=NOW + TTL)
    assert not result.verdict.passed and result.probe.state == "expired"
    assert result.verdict.ready_until is None


@pytest.mark.parametrize("field,value", [("executor_id", "other"), ("epoch", 1), ("probe_id", "p0")])
def test_only_active_current_executor_probe_can_pass(field, value):
    executor, probe, _ = issue()
    stale = replace(probe, **{field: value})
    assert not answer(executor, stale).verdict.passed


def test_probes_cannot_overlap_for_same_executor_epoch():
    executor, probe, _ = issue()
    with pytest.raises(NotAllowed):
        issue(executor, current_probe=probe, probe_id="p2")
    _, next_probe, _ = issue(executor, current_probe=probe, now=NOW + TTL, probe_id="p2")
    assert next_probe.probe_id == "p2"


def test_live_wait_refreshes_but_boundary_wait_cannot_revive():
    executor, probe, _ = issue()
    ready = answer(executor, probe).executor
    renewed = refresh_on_wait(ready, 2, NOW + ONE, TTL)
    assert renewed.ready_until == NOW + ONE + TTL
    expired = refresh_on_wait(renewed, 2, renewed.ready_until, TTL)
    assert expired.status == "offline"
    assert refresh_on_wait(expired, 2, NOW + TTL * 2, TTL) == expired


def test_missing_legacy_deadline_fails_closed():
    assert expire_readiness(Readiness("exec", 2, "ready"), NOW).status == "offline"


def test_reconnect_invalidates_ready_and_previous_epoch_probe():
    executor, probe, _ = issue()
    ready = answer(executor, probe).executor
    resumed = reconnect(ready, 3)
    assert resumed.status == "enrolling" and resumed.ready_until is None
    assert not answer(resumed, probe).verdict.passed
    with pytest.raises(NotAllowed):
        refresh_on_wait(resumed, 2, NOW + ONE, TTL)
    with pytest.raises(NotAllowed):
        reconnect(resumed, 3)


@pytest.mark.parametrize("status", ["ready", "enrolling", "disabled"])
def test_executor_cannot_self_assert_server_owned_state(status):
    with pytest.raises(NotAllowed):
        self_report(Readiness("exec", 2), 2, status)


def test_self_reports_clear_readiness_without_replacing_probe():
    executor, probe, _ = issue()
    ready = answer(executor, probe).executor
    busy = self_report(ready, 2, "busy")
    assert busy.status == "busy" and busy.ready_until is None
    assert refresh_on_wait(busy, 2, NOW + ONE, TTL) == busy
    enrolling, next_probe, _ = issue(busy, current_probe=replace(probe, state="passed"), probe_id="p2")
    assert answer(enrolling, next_probe, active="p2").verdict.passed


def test_disabled_remains_disabled_across_poll_reconnect_report_and_probe():
    disabled = Readiness("exec", 2, "disabled")
    assert refresh_on_wait(disabled, 2, NOW, TTL) == disabled
    assert reconnect(disabled, 3).status == "disabled"
    with pytest.raises(NotAllowed):
        self_report(disabled, 2, "offline")
    with pytest.raises(NotAllowed):
        issue(disabled)


def test_nonpositive_ttl_cannot_set_ready():
    executor, probe, _ = issue()
    with pytest.raises(ValueError):
        answer_probe(
            executor, 2, probe, active_probe_id="p1", answer="sample challenge",
            now=NOW, ready_ttl=timedelta(0),
        )
