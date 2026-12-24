"""POST /mcp/presence: a client program reports the state of its sessions. Which one and what state, nothing else.

Any Room key may report for any known instance: Codex and Claude of one computer signal through one key.
A signal grants no lease, access or work, it moves only the mark on the owner's screen."""
from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse
from vera_shared.office import live_signal

from vera_mcp.auth import REALM_SCOPE_KEY, ROOM_REALM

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
    return JSONResponse({"known": await live_signal.record(states) if states else []})


__all__ = ["PRESENCE_PATH", "presence"]
