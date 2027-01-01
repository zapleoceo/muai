"""The hub entries that return a session with rights to its one keeper without a handle or a key.

A chat without a closed store loses its handle with every new runtime, and the name of a session with
rights is never freed by itself. The proof here is the login the owner approved for one dedicated agent
of the hub, never a name the caller writes. `ROOM_ROOT_SEAT` lists `agent:principal:session` entries
separated by commas. A same-account Studio seat also requires the verified OAuth family after @. The entries are independent: each
agent returns only its own session. Only a call the hub delegated counts: the same name behind any other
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
MAX_SEATS = 4
_NAME = re.compile(r"[a-z][a-z0-9_-]{1,31}")


@dataclass(frozen=True)
class RootSeat:
    """The dedicated agent of the hub, the account it works under and the session it keeps."""

    agent: str
    principal: str
    session: str
    family: str | None = None


def _parse(entry: str) -> RootSeat | None:
    agent, _, rest = entry.partition(":")
    principal, _, session = rest.partition(":")
    agent, principal, session = agent.strip(), principal.strip(), session.strip()
    if agent == principal and agent in {"dot", "claude-duet"}:
        session, _, family = session.partition("@")
        if re.fullmatch(r"[a-f0-9]{32}", family) and session == {"dot": "DOT", "claude-duet": "Duet"}[agent]:
            return RootSeat(agent, principal, session, family)
        return None
    if (not _NAME.fullmatch(agent) or not _NAME.fullmatch(principal) or agent == principal
            or not 0 < len(session) <= MAX_SESSION):
        return None
    return RootSeat(agent, principal, session)


def root_seats() -> tuple[RootSeat, ...]:
    """The configured entries. One damaged or ambiguous entry closes them all and is named in the log."""
    raw = flags.text("ROOM_ROOT_SEAT").strip()
    if not raw:
        return ()
    seats = [_parse(entry) for entry in raw.split(",")]
    found = [seat for seat in seats if seat is not None]
    agents = {seat.agent for seat in found}
    kept = {(seat.principal, seat.session.casefold()) for seat in found}
    # An agent keeps one session, a session has one keeper, and an account is never somebody's keeper.
    if (len(found) != len(seats) or len(seats) > MAX_SEATS or len(agents) != len(found)
            or len(kept) != len(found) or agents & {seat.principal for seat in found if seat.agent != seat.principal}):
        log.error("ROOM_ROOT_SEAT is invalid: the root entries stay closed")
        return ()
    return tuple(found)


def seat_of(service: str, client: str, family: str | None = None) -> RootSeat | None:
    """The seat of a call: `service` is the token's name, `client` the name the hub delegated."""
    if client == service:
        return None
    return next((seat for seat in root_seats() if seat.agent == client
                 and (seat.family is None or seat.family == family)), None)


def attested_session_of(ctx: Any) -> str | None:
    """The session this call may return to, set by the middleware only. None for every other caller."""
    try:
        request = ctx.request_context.request
    except ValueError:  # the SDK: no request in this context
        return None
    found = (getattr(request, "scope", None) or {}).get(ROOT_SEAT_SCOPE_KEY)
    return found if isinstance(found, str) and found else None
