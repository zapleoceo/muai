"""Общий stdio-сервер: ответы коннекторов GitHub и Брокера прежние, слово в слово."""
from __future__ import annotations

import io
import json
import sys
from typing import Any

import pytest
from vera_hub import broker_tools, github_tools
from vera_hub.broker_mcp import BrokerConnector
from vera_hub.github_mcp import GithubConnector
from vera_hub.stdio_server import StdioTools, encode_line, rpc_error, serve

GITHUB_INIT = ('{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18", '
               '"capabilities": {"tools": {"listChanged": false}}, '
               '"serverInfo": {"name": "vera-github", "version": "1.0"}}}\n')
BROKER_INIT = ('{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18", '
               '"capabilities": {"tools": {"listChanged": false}}, '
               '"serverInfo": {"name": "vera-broker", "version": "2.0"}}}\n')
PING = '{"jsonrpc": "2.0", "id": 2, "result": {}}\n'
BAD_ARGS = ('{"jsonrpc": "2.0", "id": 3, "error": {"code": -32602, '
            '"message": "arguments must be an object"}}\n')
NO_NAME = ('{"jsonrpc": "2.0", "id": 4, "error": {"code": -32601, '
           '"message": "method not found"}}\n')
NO_METHOD = ('{"jsonrpc": "2.0", "id": 5, "error": {"code": -32601, '
             '"message": "method not found"}}\n')
BAD_PARAMS = ('{"jsonrpc": "2.0", "id": "s", "error": {"code": -32601, '
              '"message": "method not found"}}\n')
UNKNOWN = ('{"jsonrpc": "2.0", "id": 6, "result": {"content": [{"type": "text", '
           '"text": "{\\"error\\":\\"unknown tool nope\\"}"}], "isError": true}}\n')

LINES = "\n".join([
    '{"jsonrpc":"2.0","method":"notifications/initialized"}',
    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
    '{"jsonrpc":"2.0","id":2,"method":"ping"}',
    '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"x","arguments":[1]}}',
    '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"arguments":{}}}',
    '{"jsonrpc":"2.0","id":5,"method":"resources/list"}',
    "not json",
    '{"jsonrpc":"2.0","id":"s","method":"tools/call","params":"bad"}',
    '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"nope","arguments":{}}}',
]) + "\n"


def _connectors() -> list[tuple[StdioTools, str]]:
    return [(GithubConnector(""), GITHUB_INIT), (BrokerConnector("", writes=True), BROKER_INIT)]


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [0, 1])
async def test_both_connectors_answer_as_before_word_for_word(index, monkeypatch, capsys):
    conn, init = _connectors()[index]
    monkeypatch.setattr(sys, "stdin", io.StringIO(LINES))
    await serve(conn)
    out = capsys.readouterr().out
    assert sorted(out.splitlines(keepends=True)) == sorted(
        [init, PING, BAD_ARGS, NO_NAME, NO_METHOD, BAD_PARAMS, UNKNOWN])


@pytest.mark.asyncio
async def test_tool_lists_and_rights_are_unchanged():
    async def listed(conn: StdioTools) -> list[dict[str, Any]]:
        reply = await conn.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
        assert reply is not None and reply["id"] == 9
        return reply["result"]["tools"]

    assert await listed(GithubConnector("")) == [t.spec() for t in github_tools.ALL_TOOLS]
    assert await listed(BrokerConnector("", writes=True)) == [
        t.view() for t in broker_tools.READ_TOOLS + broker_tools.WRITE_TOOLS]
    reader = [t["name"] for t in await listed(BrokerConnector(""))]
    assert reader == [t.name for t in broker_tools.READ_TOOLS]
    off = await BrokerConnector("").handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "write", "arguments": {}}})
    assert off is not None
    text = off["result"]["content"][0]["text"]
    assert text == '{"error":"write tools are off for this connector"}'


@pytest.mark.asyncio
async def test_notifications_get_no_answer():
    for conn, _ in _connectors():
        assert await conn.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
        assert await conn.handle(["not", "a", "dict"]) is None


def test_line_and_error_shapes():
    assert rpc_error(7, -32601, "method not found") == {
        "jsonrpc": "2.0", "id": 7, "error": {"code": -32601, "message": "method not found"}}
    assert encode_line({"text": "Вера \ud800"}) == '{"text": "Вера ?"}\n'
    assert json.loads(encode_line({"a": 1})) == {"a": 1}
