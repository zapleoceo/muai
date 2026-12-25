"""POST /mcp/presence: a client program reports the state of its sessions. Which one and what state, nothing else.

A key reports only for the instances registered under it, and only while the named handle is the current one.
Anything else is dropped without a word: the answer is the same, so a key cannot learn that an id exists."""
from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse
from vera_shared.office import live_signal

from vera_mcp.auth import CLIENT_SCOPE_KEY, REALM_SCOPE_KEY, ROOM_REALM

PRESENCE_PATH = "/mcp/presence"
MAX_BODY_BYTES = 16 * 1024
MAX_SESSIONS = 100


def _states(body: object) -> dict[str, str]:
    sessions = body.get("sessions") if isinstance(body, dict) else None
    if not isinstance(sessions, dict) or len(sessions) > MAX_SESSIONS:
        raise ValueError
    if any(not isinstance(state, str) or state not in live_signal.STATES for state in sessions.values()):
        raise ValueError
    return sessions


async def presence(request: Request) -> JSONResponse:
    if request.scope.get(REALM_SCOPE_KEY) != ROOM_REALM:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    try:
        raw = await request.body()
        states = _states(await request.json() if len(raw) <= MAX_BODY_BYTES else None)
    except ValueError:
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    await live_signal.record(states, request.scope[CLIENT_SCOPE_KEY])
    return JSONResponse({"ok": True})


__all__ = ["PRESENCE_PATH", "presence"]
