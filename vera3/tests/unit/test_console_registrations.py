"""Сессии реестра, границы доверия и состояние на момент чтения."""
from __future__ import annotations

from datetime import timedelta

import pytest
from console_kit import client, console_app
from dashboard.console.overview_repo import environments
from dashboard.console.registrations import registrations
from sqlalchemy import select, update
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.registry import enrollment
from vera_shared.room.lease_instances import register_instance
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _enroll(label, version=2):
    issued = await register_instance(principal="fixture", label=label)
    claim = enrollment.HelloClaim("shell", "device", "fixture" if version == 2 else None,
                                  ("Sample",), registration_version=version)
    await enrollment.office_hello("fixture", issued["instance"], claim)
    return issued


async def test_all_instances_even_without_activity_and_no_handles(sqlite_db):
    a = await _enroll("same")
    b = await _enroll("same", version=1)
    c = await register_instance(principal="fixture", label="li_fixture~private",
                                client_info={"executor_model": "fixture-1", "secret": "private-data"})
    await enrollment.office_state("fixture", a["instance"], "offline", None, None)
    async with sqlite_db() as s:
        await s.execute(update(OfficeExecutorRow).where(OfficeExecutorRow.executor_id == b["instance_id"])
                        .values(last_seen_at=utc_naive_now() - timedelta(days=40), account="unverified"))
    async with client(console_app()) as api:
        response = await api.get("/console/api/overview")
    assert response.status_code == 200
    rows = response.json()["registrations"]
    assert {row["status"] for row in rows} == {"instance_only", "offline", "enrolling"}
    assert len({row["reference"] for row in rows}) == 3
    assert all(r["quota_report"] is None and r["verified_projects"] == [] for r in rows)
    assert sum(r["account"] == "fixture" for r in rows) == 1
    assert [r["configured_model"] for r in rows if r["configured_model"]] == ["fixture-1"]
    assert "private-data" not in response.text
    assert not response.json()["executors"]
    assert "unverified" not in response.text and "li_fixture" not in response.text
    for item in (a, b, c):
        assert item["instance_id"] not in response.text and item["instance"] not in response.text


async def test_report_only_from_current_epoch(sqlite_db):
    a = await _enroll("A")
    await enrollment.office_state("fixture", a["instance"], "busy", "low", None)
    async with sqlite_db() as s:
        row, = await registrations(s, utc_naive_now())
        assert row.quota_report == "low" and row.status_source == "report"
    resumed = await register_instance(principal="fixture", resume=a["instance"])
    async with sqlite_db() as s:
        row, = await registrations(s, utc_naive_now())
        assert row.status == "reconnect" and not row.account and not row.claimed_projects
    await enrollment.office_hello("fixture", resumed["instance"], enrollment.HelloClaim(
        "shell", "device", "fixture", (), registration_version=2))
    async with sqlite_db() as s:
        row, = await registrations(s, utc_naive_now())
        assert row.quota_report is None and row.status == "enrolling"


async def test_lease_changed_after_read_only_hides_affected_environment(sqlite_db):
    async with sqlite_db() as s:
        for room in ("A", "B"):
            issued = await _enroll(room)
            s.add(RoomTaskRow(room=room, task_id="same", created_by="fixture",
                              lease_holder="fixture", holder_session=room, status="in_progress",
                              lease_until=utc_naive_now() + timedelta(minutes=5),
                              fencing_token=1, holder_instance=issued["instance_id"], holder_epoch=1))
    async with sqlite_db() as s:
        leases = list(await s.scalars(select(RoomTaskRow)))
        bindings = await environments(s, leases)
        assert len(bindings) == 2
        async with client(console_app()) as api:
            snapshot = (await api.get("/console/api/overview")).json()
            board = (await api.get("/console/api/queue/board")).json()
        refs = {r["raw_label"]: r["reference"] for r in snapshot["registrations"]}
        assert {r["label"] for r in snapshot["registrations"]} == {"Fixture, device"}
        assert len(set(refs.values())) == 2
        assert {e["session"]: e["registration_reference"] for e in snapshot["executors"]} == refs
        assert {t["holder"]["session"]: t["holder"]["reference"] for t in board["items"]} == refs
        await s.execute(update(RoomTaskRow).where(RoomTaskRow.room == "A").values(fencing_token=2)
                        .execution_options(synchronize_session=False))
        assert await environments(s, leases) == {("fixture", "B"): bindings[("fixture", "B")]}


async def test_unnamed_instance_gets_stable_readable_label(sqlite_db):
    bare = await register_instance(principal="fixture")
    named = await _enroll(None)
    async with sqlite_db() as s:
        first = {r.raw_label for r in await registrations(s, utc_naive_now())}
    await register_instance(principal="fixture", resume=bare["instance"])
    async with sqlite_db() as s:
        second = {r.raw_label for r in await registrations(s, utc_naive_now())}
    assert first == second and "Без имени" not in first
    assert {label.split(" · ")[0] for label in first} == {"fixture", "shell"}
    assert all(len(label.split(" · ")[1]) == 6 for label in first)
    assert not any(bare["instance_id"] in label or named["instance_id"] in label for label in first)


async def test_confirmed_hub_client_only_visible_in_current_registration(sqlite_db):
    from dashboard.console.vera.room_access_guard import binding_ref, lock_registration
    from vera_hub.auth import AgentCtx
    from vera_hub.room_pairing import verify_response
    from vera_shared.db.models_hub import HubAgentRow
    from vera_shared.room.hub_pairing import begin, confirm
    from vera_shared.room.lease_check import verified_for_update

    issued = await _enroll("paired")
    handle = issued["instance"]
    await enrollment.office_state("fixture", handle, "busy", "ok", None)
    async with sqlite_db() as db:
        db.add(HubAgentRow(id=17, name="actor", token_hash="fixture"))
        secret = await begin(db, "fixture", handle)
        instance = await verified_for_update(db, "fixture", handle)
        proof = await verify_response(db, instance, AgentCtx(17, "actor", ()), secret)
        assert proof
        before, = await registrations(db, utc_naive_now())
        assert before.hub_client_id is None
        assert await confirm(db, "fixture", handle, proof, same_owner=True, online=True)
        after, = await registrations(db, utc_naive_now())
        assert after.hub_client_id == 17
        ref = binding_ref(instance.instance_id, instance.epoch, 17)
        assert await lock_registration(db, ref, 17)
        assert not await lock_registration(db, ref, 18)
        assert secret not in after.model_dump_json()
    await register_instance(principal="fixture", resume=handle)
    async with sqlite_db() as db:
        resumed, = await registrations(db, utc_naive_now())
        assert resumed.hub_client_id is None
        assert not await lock_registration(db, ref, 17)
