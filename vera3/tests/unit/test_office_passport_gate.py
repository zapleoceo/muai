"""v3 без модели не ready и без назначений.

v1/v2 не затронуты: проба делает их ready, как на master."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from vera_shared.db import (  # noqa: F401 — таблицы для sqlite_db
    models_office_registry,
    models_office_routing,
    models_room_lease,
)
from vera_shared.office.dispatch.wiring import shadow_router
from vera_shared.office.ports.router import RouteContext
from vera_shared.office.registry import enrollment, passport, probing
from vera_shared.office.registry.directory import PgExecutorDirectory
from vera_shared.office.routing.grants_service import set_project_grants
from vera_shared.room.lease_instances import register_instance

pytestmark = pytest.mark.asyncio
FULL = passport.Profile(model={"declared": "opus-5.5"}, account_label="first@example.invalid",
                        account_provider="anthropic")
WAIT_KEYS = {"offers", "probes", "cursor", "status", "ready_until"}


class Access:
    async def verified(self, executor_id, epoch, now, *, session=None):
        return frozenset({"Vera"})


@pytest.fixture(autouse=True)
def _tiers(monkeypatch):
    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", "claude:primary")
    monkeypatch.setattr(probing, "PROBE_RETRY_PAUSE", timedelta(0))


def _claim(version: int, profile: passport.Profile | None = None) -> enrollment.HelloClaim:
    account = "claude" if version >= 2 else None
    return enrollment.HelloClaim("claude-code", "acer", account, ("Vera",), 2, version, profile)


async def _hello(version: int, profile: passport.Profile | None = None) -> tuple[str, str, dict]:
    issued = await register_instance(principal="claude")
    out = await enrollment.office_hello("claude", issued["instance"], _claim(version, profile))
    return issued["instance_id"], issued["instance"], out


async def _probe_to_ready(handle: str) -> dict:
    wait = await probing.office_wait("claude", handle)
    probe = wait["probes"][0]
    reply = await probing.office_probe_result("claude", handle, probe["probe_id"], probe["challenge"])
    assert reply.verdict.passed and reply.current_status == "ready"
    return wait


async def _routed(sqlite_db) -> tuple[str, tuple[str, ...]]:
    from vera_shared.db.models_office_routing import OfficeRoutingRuleRow
    await set_project_grants(room="main", project="Vera", principals=["claude"],
                             changed_by="dima", reason="тест")
    async with sqlite_db() as s:
        s.add(OfficeRoutingRuleRow(version=1, task_type="default", candidates=["primary"],
                                   conditions={}, active=True, changed_by="dima", reason="r"))
        await s.commit()
    decision = await shadow_router(directory=PgExecutorDirectory(Access())).decide(
        RouteContext("main", "t-1", "Vera", "default", 1), datetime.now(UTC))
    return decision.reason, decision.executor_ids


async def test_empty_v3_gets_no_probe_and_no_assignment(sqlite_db) -> None:
    _, handle, out = await _hello(3)
    assert out["passport_complete"] is False and out["status"] == "enrolling"
    wait = await probing.office_wait("claude", handle)
    assert wait["probes"] == [] and wait["offers"] == [] and wait["status"] == "enrolling"
    assert wait["passport_incomplete"] is True and wait["ready_until"] is None
    assert await _routed(sqlite_db) == ("none_eligible", ())


async def test_filled_v3_becomes_ready_and_is_routed(sqlite_db) -> None:
    executor_id, handle, out = await _hello(3, FULL)
    assert out["passport_complete"] is True
    wait = await _probe_to_ready(handle)
    assert "passport_incomplete" not in wait
    assert await _routed(sqlite_db) == ("ranked", (executor_id,))


async def test_v3_filled_later_by_office_report_becomes_ready(sqlite_db) -> None:
    executor_id, handle, _ = await _hello(3, passport.Profile(plan="Max"))
    assert (await probing.office_wait("claude", handle))["probes"] == []
    await passport.office_report("claude", handle, passport.UsageReport(FULL))
    await _probe_to_ready(handle)
    assert await _routed(sqlite_db) == ("ranked", (executor_id,))


async def test_ready_executor_drops_out_after_empty_v3_hello(sqlite_db) -> None:
    _, handle, _ = await _hello(2)
    await _probe_to_ready(handle)
    out = await enrollment.office_hello("claude", handle, _claim(3))
    assert out["status"] == "enrolling" and out["passport_complete"] is False
    assert await _routed(sqlite_db) == ("none_eligible", ())


async def test_open_probe_is_not_counted_for_incomplete_v3(sqlite_db) -> None:
    _, handle, _ = await _hello(2)
    probe = (await probing.office_wait("claude", handle))["probes"][0]
    await enrollment.office_hello("claude", handle, _claim(3))
    with pytest.raises(ValueError, match="passport incomplete"):
        await probing.office_probe_result("claude", handle, probe["probe_id"], probe["challenge"])


@pytest.mark.parametrize("version", [1, 2])
async def test_v1_and_v2_become_ready_without_passport_as_on_master(sqlite_db, version) -> None:
    executor_id, handle, out = await _hello(version)
    assert "passport_complete" not in out
    wait = await _probe_to_ready(handle)
    assert set(wait) == WAIT_KEYS
    assert await _routed(sqlite_db) == ("ranked", (executor_id,))


async def test_model_without_provider_account_still_needs_probe(sqlite_db):
    _, handle, out = await _hello(3, passport.Profile(model={"declared": "Model 2"}))
    assert out["passport_complete"] is True and out["status"] == "enrolling"
    assert await _routed(sqlite_db) == ("none_eligible", ())
    await _probe_to_ready(handle)
