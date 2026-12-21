"""Enroll through the same MCP transport and credentials as subsequent Room calls."""

import httpx


async def enrolled_instance(client: httpx.AsyncClient, token: str, *, report: bool = True) -> str:
    async def call(name, **arguments):
        response = await client.post("/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={"jsonrpc": "2.0", "id": name, "method": "tools/call",
                 "params": {"name": name, "arguments": arguments}})
        assert response.status_code == 200
        result = response.json()["result"]
        assert not result.get("isError"), result
        data = result["structuredContent"]
        assert data["ok"]
        return data

    registered = await call("room_executor_register", model="fixture-1", label="Integration")
    handle = registered["instance"]
    rules = registered["rules"]
    await call("room_rules_ack", instance=handle, version=rules["version"], sha256=rules["sha256"])
    if report and registered.get("passport_request"):
        await call("room_executor_report", instance=handle, work=[])
    return handle
