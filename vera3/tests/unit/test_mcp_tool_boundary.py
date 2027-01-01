"""Every refusal reaches the client with a code and a reason; a defect reaches it as a number only."""
from __future__ import annotations

import logging
import re

import pytest
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from vera_mcp import link_tools, room_common, server
from vera_mcp.tool_boundary import GuardedServer, raised_by_us
from vera_shared.room import task_wait
from vera_shared.room.task_errors import TaskBusy, TaskNotFound

pytestmark = pytest.mark.asyncio
SECRET = "SELECT secret FROM t -- sk-live-123"


async def said(tool, **args) -> str:
    app = GuardedServer("t")
    app.tool()(tool)
    with pytest.raises(ToolError) as refused:
        await app.call_tool(tool.__name__, args)
    return str(refused.value).removeprefix(f"Error executing tool {tool.__name__}: ")


async def test_own_refusals_keep_their_text_and_get_a_code():
    async def closed_room() -> None:
        room_common._room("private")

    async def bad_period(start: str) -> None:
        link_tools.moment(start)

    async def bad_wait() -> None:
        await task_wait.wait(room="main", task_id="t", agent="a", fencing_token=1, until_seconds=1, reason="r")

    assert (await said(closed_room)).startswith("invalid_request: room 'private' is not open")
    assert "ISO" in await said(bad_period, start="вчера")
    assert (await said(bad_wait)).startswith("invalid_request: until_seconds must be")


async def test_listed_refusals_need_no_wrapper():
    async def busy() -> None:
        raise TaskBusy("held: codex")

    async def missing() -> None:
        raise TaskNotFound("main", "card-1")

    assert await said(busy) == "task_busy: held: codex"
    assert (await said(missing)).startswith("task_not_found: ")


@pytest.mark.parametrize("kind", [ValueError, RuntimeError, LookupError, PermissionError, OSError])
async def test_foreign_exception_gives_a_number_that_the_log_explains(kind, caplog):
    async def broken() -> None:
        raise kind(SECRET)

    with caplog.at_level(logging.ERROR, "vera_mcp.tool_boundary"):
        text = await said(broken)
    assert SECRET not in text and "Traceback" not in text
    number = re.match(r"internal_error: .*номер ([0-9a-f]{12})\.", text)[1]
    [record] = [r for r in caplog.records if number in r.getMessage()]
    assert SECRET in str(record.exc_info[1])


async def test_defect_on_our_own_line_is_not_a_refusal():
    try:
        room_common._room(["unhashable"])  # fails inside our module, but nobody raised it on purpose
    except Exception as exc:  # noqa: BLE001
        assert not raised_by_us(exc)
    else:
        pytest.fail("expected a TypeError")
    assert not raised_by_us(ValueError("never raised"))


async def test_deliberate_and_protocol_errors_pass_through():
    async def told() -> None:
        raise ToolError("as is")

    async def protocol() -> None:
        raise MCPError(-32000, "protocol")

    assert await said(told) == "as is"
    app = GuardedServer("t")
    app.tool()(protocol)
    with pytest.raises(MCPError):
        await app.call_tool("protocol", {})


async def test_contract_of_a_tool_does_not_change():
    def plain(n: int, ctx: Context) -> dict[str, int]:
        """Doc."""
        return {"n": n}

    app = GuardedServer("t")
    app.tool()(plain)
    [tool] = await app.list_tools()
    assert (tool.name, tool.description, list(tool.input_schema["properties"])) == ("plain", "Doc.", ["n"])
    assert (await app.call_tool("plain", {"n": 2})).structured_content == {"n": 2}


async def test_every_server_is_guarded():
    assert isinstance(server.build_mcp(), GuardedServer) and isinstance(server.build_room_mcp(), GuardedServer)
