"""The Room boundary reads its caller once per call, and each parallel call sees only its own caller.

Before `room_caller` an ordinary call read the instance profile two to four times: the admission check, the
reader of personal cards for DOT, `registration_gate` inside the tool and `session_of` of the short tools."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.mcpserver import Context
from test_open_pool import _join
from test_room_inbox_event import ctx
from vera_mcp import (
    office_executor_tools,
    office_rules,
    room_caller,
    room_enrollment,
    short_tools,
)
from vera_mcp import room_tools as r
from vera_mcp.room_admission import require_executor
from vera_mcp.room_caller import calling_as, collect_caller, current_caller
from vera_mcp.room_common import Instance
from vera_mcp.room_handoff_tools import HANDOFF_TOOLS
from vera_mcp.room_inbox_wait import WAIT_TOOLS, room_inbox_wait
from vera_mcp.short_access import NOT_REGISTERED
from vera_mcp.short_task_read import READ_TASK_TOOLS
from vera_mcp.short_task_tools import WORK_TASK_TOOLS
from vera_mcp.short_task_update import UPDATE_TASK_TOOLS
from vera_mcp.short_tools import MESSAGE_TOOLS
from vera_shared.room import privacy, tasks
from vera_shared.room.lease_check import StaleInstance, instance_profile
from vera_shared.room.lease_instances import register_instance

pytestmark = pytest.mark.asyncio
CLOSED = SimpleNamespace(personal=True, project="Vera")
# The same choice as `build_room_mcp`: these Room tools run only under `require_executor`.
PROTECTED = [tool for tool in (*r.ROOM_TOOLS, *HANDOFF_TOOLS, *WAIT_TOOLS)
             if (tool.__name__.startswith("room_task") and tool.__name__ != "room_task_intake")
             or tool.__name__ in {"room_inbox", "room_inbox_wait", "room_post", "room_history", "room_message_get"}]
SHORT = [tool for tool in (*MESSAGE_TOOLS, *WORK_TASK_TOOLS, *READ_TASK_TOOLS, *UPDATE_TASK_TOOLS)
         if tool.__name__ != "hello"]


@pytest.fixture(autouse=True)
def _rooms(monkeypatch):
    monkeypatch.setenv("ROOM_NAMES", "main")


@pytest.fixture
def reads(monkeypatch) -> list[str]:
    """Every read of a profile, wherever the Room code makes it. A rules ack writes and is not counted."""
    seen: list[str] = []

    async def spy(principal, handle, *, acknowledgement=None):
        if acknowledgement is None:
            seen.append(handle)
        return await instance_profile(principal, handle, acknowledgement=acknowledgement)

    for module in (room_caller, room_enrollment, short_tools, privacy, office_executor_tools):
        monkeypatch.setattr(module, "instance_profile", spy)
    return seen


async def _plain() -> None:
    await tasks.open_task(room="main", task_id="plain", agent="office_dashboard", title="Plain", paths=None,
                          project="Vera")


@pytest.mark.parametrize(("actor", "session"), [("claude", "Fresh"), ("dot", "DOT"), ("dot", "Dev")])
async def test_a_usual_call_reads_the_profile_once(sqlite_db, reads, actor, session):
    await _plain()
    joined = await _join(sqlite_db, actor, session)
    handle, call = joined["instance"], {"ctx": ctx(actor), "instance": joined["instance"]}
    short = {tool.__name__: tool for tool in SHORT}
    calls = [
        ("room_inbox", require_executor(r.room_inbox), {}),
        ("room_post", require_executor(r.room_post), {"body": "x", "status": "request", "task_id": "plain"}),
        ("room_task_claim", require_executor(r.room_task_claim), {"task_id": "plain", "session": session}),
        ("room_task_next", require_executor(r.room_task_next), {"session": session}),
        ("inbox", short["inbox"], {}),
        ("post", short["post"], {"body": "x"}),
        ("task_list", short["task_list"], {"queue": "mine"}),
        ("task_claim", short["task_claim"], {"task_id": "plain"}),
        ("task_next", short["task_next"], {}),
    ]
    for name, tool, arguments in calls:
        reads.clear()
        answer = await tool(**call, **arguments)
        assert answer.get("ok", True) is not False, (name, answer)
        assert reads == [handle], name
        assert current_caller() is None, name


async def test_hello_reads_the_profile_once_after_writing_it(sqlite_db, reads):
    entered = await short_tools.hello(ctx("claude"), model="claude-opus-5-6", label="Check", session="Hello")
    # One read belongs to the registration itself (its model in the answer), one serves the rest of the call.
    assert entered["ok"] and reads == [entered["instance"]] * 2


async def test_parallel_calls_of_two_agents_see_only_their_own_caller(sqlite_db, reads):
    duet, fresh = await _join(sqlite_db, "claude-duet", "Duet"), await _join(sqlite_db, "claude", "Fresh")
    inside, both = [], asyncio.Event()

    async def probe(ctx: Context, instance: Instance = None) -> dict[str, Any]:
        inside.append(instance)
        if len(inside) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 5)  # both calls are inside the boundary at once
        caller = current_caller()
        assert privacy.may_name(CLOSED)  # reading is open to both
        return {"agent": caller.agent, "instance": caller.instance, "personal": caller.personal,
                "session": await short_tools.session_of(caller.agent, instance)}

    checked = require_executor(probe)
    one, two = await asyncio.gather(checked(ctx=ctx("claude-duet"), instance=duet["instance"]),
                                    checked(ctx=ctx("claude"), instance=fresh["instance"]))
    assert one == {"agent": "claude-duet", "instance": duet["instance"], "personal": True, "session": "Duet"}
    assert two == {"agent": "claude", "instance": fresh["instance"], "personal": False, "session": "Fresh"}
    assert sorted(reads) == sorted([duet["instance"], fresh["instance"]]) and current_caller() is None


async def test_the_caller_is_reset_after_a_failed_call(sqlite_db):
    fresh = await _join(sqlite_db, "claude", "Fresh")

    async def broken(ctx: Context, instance: Instance = None) -> dict[str, Any]:
        assert current_caller() is not None
        raise RuntimeError("tool failed")

    with pytest.raises(RuntimeError, match="tool failed"):
        await require_executor(broken)(ctx=ctx("claude"), instance=fresh["instance"])
    assert current_caller() is None


@pytest.mark.parametrize("registered", [False, None])
async def test_every_tool_refuses_without_registration_as_before(sqlite_db, registered):
    """`registered=False`: a handle without a model, None: no handle at all. The tool itself never runs."""
    handle = None
    if registered is False:
        handle = (await register_instance(principal="claude", label="Bare", session="Bare"))["instance"]
    refusal = {"ok": False, "agent": "claude", "rules_outdated": True, "rules": office_rules.snapshot(),
               "required": "room_executor_register"}
    for tool in (*PROTECTED, office_executor_tools.office_accept):
        call = require_executor(tool)(ctx=ctx("claude"), instance=handle)
        if tool.__name__ == "room_task_image":
            with pytest.raises(ValueError, match="room_executor_register"):
                await call
        else:
            assert await call == refusal, tool.__name__
    for tool in SHORT:
        assert await tool(ctx=ctx("claude"), instance=handle) == {
            "ok": False, "reason": NOT_REGISTERED, "next": "hello"}, tool.__name__
    assert current_caller() is None


async def test_a_foreign_handle_is_refused_as_before(sqlite_db):
    other = await _join(sqlite_db, "codex", "Other")
    for tool in (r.room_task_next, r.room_post, office_executor_tools.office_accept):
        with pytest.raises(StaleInstance):
            await require_executor(tool)(ctx=ctx("claude"), instance=other["instance"], body="x")


@pytest.mark.parametrize(("actor", "session"), [
    ("claude-duet", "Duet"), ("dot", "DOT"), ("codex", "DOT"), ("dot", "Dev"), ("codex", "Fresh"),
    ("claude", "DOT"), ("claude", "Fresh")])
async def test_the_senders_for_the_owner_are_the_same_callers_as_before(sqlite_db, actor, session):
    joined = await _join(sqlite_db, actor, session)
    for handle in (joined["instance"], None):
        assert (await collect_caller(actor, handle)).personal is await privacy.reader(actor, handle), handle


async def test_a_written_profile_is_used_for_the_rest_of_the_call(sqlite_db, reads):
    joined = await _join(sqlite_db, "claude", "Fresh", missing="rules")
    handle = joined["instance"]
    with calling_as(await collect_caller("claude", handle)):
        assert (await room_enrollment.onboarding("claude", handle))["rules_outdated"]
        await room_enrollment.room_rules_ack(ctx("claude"), handle, office_rules.VERSION, office_rules.DIGEST)
        assert await room_enrollment.onboarding("claude", handle) == {}
        assert reads == [handle]
        await room_enrollment.room_executor_register(ctx("claude"), model="claude-opus-5-6", resume=handle)
        assert current_caller() is None
    assert current_caller() is None


async def test_an_old_profile_is_read_again(sqlite_db, reads, monkeypatch):
    """A long poll checks the current row at its end, as it did before."""
    joined = await _join(sqlite_db, "claude", "Fresh")
    handle = joined["instance"]
    with calling_as(await collect_caller("claude", handle)) as first:
        assert await room_caller.caller_session("claude", handle) == "Fresh"
        assert reads == [handle]
        monkeypatch.setattr(room_caller, "FRESH_S", 0.0)
        assert await room_caller.caller_session("claude", handle) == "Fresh"
        assert reads == [handle, handle] and current_caller() is not first
        assert current_caller().personal is first.personal
        # Another handle in the same call is never answered from this caller.
        other = await _join(sqlite_db, "claude", "Other")
        assert await room_caller.caller_session("claude", other["instance"]) == "Other"


async def test_a_short_long_poll_checks_the_current_row_at_its_end(sqlite_db, reads):
    """The pause is shorter than `FRESH_S`, and the answer still comes from the row, not from the start of the call."""
    joined = await _join(sqlite_db, "claude", "Fresh")
    handle = joined["instance"]
    with calling_as(await collect_caller("claude", handle)):
        assert reads == [handle]
        answer = await room_inbox_wait(ctx("claude"), timeout_s=1, instance=handle, session="Fresh")
        assert answer["timed_out"] and reads == [handle, handle]
