"""Временная роль не переходит по имени и не даёт дополнительных прав на карточки."""
from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard import machine_watch
from test_room_inbox_event import ctx
from vera_mcp import machine_tools
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import live_signal, machine_leads, pm_presence
from vera_shared.office.registry import probing
from vera_shared.room import passport_poll
from vera_shared.room.lease_check import StaleInstance
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.lease_keys import DUTY_KEY
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


async def _join(db_session, name="DOT", principal="codex", computer="Acer"):
    issued = await register_instance(principal=principal, session=name, label=name,
                                     client_info={DUTY_KEY: {"computer": "acer"}, "executor_model": "gpt-6"})
    async with db_session() as db:
        inst = await db.get(Instance, issued["instance_id"])
        assert DUTY_KEY not in inst.client_info
        db.add(Reg(executor_id=inst.instance_id, principal=principal, runtime="test",
                   machine=computer, last_seen_at=utc_naive_now()))
    return issued


async def _act(joined, duty=None, computer=None):
    return await machine_tools.machine_sessions(ctx(joined["principal"]), instance=joined["instance"],
                                                computer=computer, duty=duty)


async def _beat(db_session, joined, state):
    async with db_session() as db:
        inst = await db.get(Instance, joined["instance_id"])
        key = f"{inst.instance_id}~{inst.secret_sha256}"
    await live_signal.record({key: state}, joined["principal"])


@pytest.mark.parametrize(("principal", "name"), [("dot", "DOT"), ("codex", "DOT"), ("claude", "Worker")])
async def test_any_session_volunteers_only_for_itself_and_only_at_home(sqlite_db, principal, name):
    """The owner, 01.01.2027: the Studio works without DOT, so the duty is not bound to its name."""
    first = await _join(sqlite_db, name, principal)
    other = await _join(sqlite_db, "Other", principal)
    assert (await _act(first))["handout"] == "server_pm"
    assert not (await _act(first, "take", "asus"))["ok"]
    answer = await _act(first, "take")
    assert answer["ok"] and answer["lead"] == name and answer["handout"] == "lead"
    assert (await machine_tools.duty_note(principal, first["instance"]))["no_card"] == machine_tools.SELF
    for action in ("take", "release"):
        assert not (await _act(other, action))["ok"]
    assert (await _act(other))["lead"] == name
    assert (await _act(first, "release"))["handout"] == "server_pm"
    assert (await _act(other, "take"))["lead"] == "Other"
    assert (await machine_tools.duty_note(principal, first["instance"]))["lead"] == "Other"


async def test_old_default_and_saved_choice_give_no_duty_and_are_preserved(sqlite_db):
    agent = await _join(sqlite_db, "claude_acer_agents_logic", "claude")
    async with sqlite_db() as db:
        db.add(Item(kind=machine_leads.KIND, id="acer", body={"session": "claude_acer_agents_logic"}))
    await machine_watch.check_leads()
    assert not (await _act(agent))["lead"]
    async with sqlite_db() as db:
        assert (await db.get(Item, (machine_leads.KIND, "acer"))).body["session"] == "claude_acer_agents_logic"


async def test_dot_cannot_displace_someone_else_or_use_a_stale_handle(sqlite_db):
    dot = await _join(sqlite_db)
    await _join(sqlite_db, "Worker")
    await machine_leads.assign("acer", "Worker")
    for action in ("take", "release"):
        assert not (await _act(dot, action))["ok"]
    assert (await _act(dot))["lead"] == "Worker"
    await machine_leads.assign("acer", None)
    assert (await _act(dot, "take"))["lead"] == "DOT"
    resumed = await register_instance(principal="codex", session="DOT", resume=dot["instance"])
    async with sqlite_db() as db:
        (await db.get(Reg, resumed["instance_id"])).epoch = resumed["epoch"]
    assert not (await _act(resumed))["lead"]
    with pytest.raises(StaleInstance):
        await _act(dot, "take")


@pytest.mark.parametrize("lost", ["closed", "expired", "touch"])
async def test_late_contact_before_watchdog_does_not_restore_duty(sqlite_db, lost):
    dot = await _join(sqlite_db)
    assert (await _act(dot, "take"))["lead"]
    if lost == "closed":
        await _beat(sqlite_db, dot, "closed")
    else:
        async with sqlite_db() as db:
            row = await db.get(Instance, dot["instance_id"])
            if lost == "expired":
                beat = utc_naive_now() - timedelta(seconds=live_signal.TTL_S)
                row.client_info = {**row.client_info, live_signal.KEY: {"state": "working", "beat": beat.isoformat()}}
                row.last_seen_at = beat
            else:
                row.last_seen_at = utc_naive_now() - timedelta(seconds=pm_presence.PULSE_TTL_S)
    assert (await _act(dot))["handout"] == "server_pm"
    if lost == "touch":
        await passport_poll.touch("codex", dot["instance"])
    else:
        await _beat(sqlite_db, dot, "free")
    assert (await _act(dot))["handout"] == "server_pm"
    assert (await _act(dot, "take"))["lead"] == "DOT"


@pytest.mark.parametrize("change", ["sleeping", "disabled", "offline", "archived", "moved"])
async def test_ineligible_sessions_cannot_hold_or_receive_duty(sqlite_db, change):
    dot = await _join(sqlite_db)
    assert (await _act(dot, "take"))["lead"]
    async with sqlite_db() as db:
        reg = await db.get(Reg, dot["instance_id"])
        row = await db.get(Instance, dot["instance_id"])
        if change == "archived":
            row.client_info = {**row.client_info, "archived": True}
        elif change == "moved":
            reg.machine = "Asus"
        else:
            reg.status = change
    assert (await _act(dot, computer="acer"))["handout"] == "server_pm"
    with pytest.raises(ValueError):
        await machine_leads.assign("acer", "DOT")
    await machine_watch.check_leads()
    async with sqlite_db() as db:
        row = await db.get(Instance, dot["instance_id"])
        assert DUTY_KEY not in row.client_info and row.client_info["session"] == "DOT"


async def test_current_beat_keeps_duty_while_office_contact_is_recent(sqlite_db):
    dot = await _join(sqlite_db)
    await _beat(sqlite_db, dot, "working")
    await _act(dot, "take")
    async with sqlite_db() as db:
        row = await db.get(Instance, dot["instance_id"])
        row.last_seen_at = utc_naive_now() - timedelta(minutes=20)
    await _beat(sqlite_db, dot, "free")
    await machine_watch.check_leads()
    assert (await _act(dot))["lead"] == "DOT"


async def test_late_server_pulse_cannot_restore_duty(sqlite_db):
    server = await _join(sqlite_db, "Server", "broker-claude", "Hetzner")
    await machine_leads.assign("server", "Server")
    async with sqlite_db() as db:
        inst = await db.get(Instance, server["instance_id"])
        reg = await db.get(Reg, inst.instance_id)
        reg.last_seen_at = inst.last_seen_at = utc_naive_now() - timedelta(seconds=pm_presence.PULSE_TTL_S)
    await probing.office_wait("broker-claude", server["instance"])
    assert (await _act(server))["handout"] == "server_pm"


async def test_release_and_replace_expired_session_between_watchdog_checks(sqlite_db):
    dot = await _join(sqlite_db)
    former = await _join(sqlite_db, "Worker")
    await machine_leads.assign("acer", "Worker")
    async with sqlite_db() as db:
        row = await db.get(Instance, former["instance_id"])
        row.last_seen_at = utc_naive_now() - timedelta(seconds=pm_presence.PULSE_TTL_S)
    assert (await _act(dot, "take"))["lead"] == "DOT"
    async with sqlite_db() as db:
        row = await db.get(Instance, former["instance_id"])
        assert DUTY_KEY not in row.client_info
    await passport_poll.touch("codex", former["instance"])
    assert (await _act(former))["lead"] == "DOT"
