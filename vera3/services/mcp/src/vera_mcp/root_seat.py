"""The hub entry that returns a session with rights to its one keeper without a handle or a key.

A chat without a closed store loses its handle with every new runtime, and the name of a session with
rights is never freed by itself. The proof here is the login the owner approved for one dedicated agent
of the hub, never a name the caller writes. `ROOM_ROOT_SEAT` is `agent:principal:session`; empty means
that the entry does not exist. Only a call the hub delegated counts: the same name behind any other
token is an ordinary client."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from vera_shared import flags

log = logging.getLogger(__name__)

ROOT_SEAT_SCOPE_KEY = "mcp_root_seat"
MAX_SESSION = 128
_NAME = re.compile(r"[a-z][a-z0-9_-]{1,31}")


@dataclass(frozen=True)
class RootSeat:
    """The dedicated agent of the hub, the account it works under and the session it keeps."""

    agent: str
    principal: str
    session: str


def root_seat() -> RootSeat | None:
    """The configured entry. A damaged value closes it and is named in the log once per read."""
    raw = flags.text("ROOM_ROOT_SEAT").strip()
    if not raw:
        return None
    agent, _, rest = raw.partition(":")
    principal, _, session = rest.partition(":")
    agent, principal, session = agent.strip(), principal.strip(), session.strip()
    if (not _NAME.fullmatch(agent) or not _NAME.fullmatch(principal) or agent == principal
            or not 0 < len(session) <= MAX_SESSION):
        log.error("ROOM_ROOT_SEAT is invalid: the root entry stays closed")
        return None
    return RootSeat(agent, principal, session)


def seat_of(service: str, client: str) -> RootSeat | None:
    """The seat of a call: `service` is the token's name, `client` the name the hub delegated."""
    if client == service:
        return None
    seat = root_seat()
    return seat if seat is not None and seat.agent == client else None


def attested_session_of(ctx: Any) -> str | None:
    """The session this call may return to, set by the middleware only. None for every other caller."""
    try:
        request = ctx.request_context.request
    except ValueError:  # the SDK: no request in this context
        return None
    found = (getattr(request, "scope", None) or {}).get(ROOT_SEAT_SCOPE_KEY)
    return found if isinstance(found, str) and found else None
