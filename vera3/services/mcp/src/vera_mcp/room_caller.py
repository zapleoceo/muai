"""Who calls a Room tool: read once per call and shared by everything that runs inside it.

`require_executor` reads the instance profile once, decides whether the caller acts for the owner's personal
channels (`Caller.personal`: sends to WhatsApp) and keeps both for the call. The tools take the profile from here instead of reading the row again. The value is reset
when the call ends, and asyncio gives every request its own copy of the context, so parallel calls never see
each other's caller. Code outside a call, or asking about another agent or handle, reads the row as before."""
from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any

from vera_shared.office import personal_keepers
from vera_shared.room.lease_check import instance_profile
from vera_shared.room.personal import private_recipient

#: A call may outlive a rules ack or a reconnect made by another call of the same handle. A profile older
#: than this is read again, so that a refusal still comes from the current row. A long poll does not wait for
#: the age: it marks the profile outdated after every pause (`outdate_profile`).
FRESH_S = 5.0


@dataclass(frozen=True)
class Caller:
    """The agent of the token, its handle, the profile of the handle and the right to send to personal WhatsApp."""

    agent: str
    instance: str | None
    profile: dict[str, Any]
    personal: bool
    read_at: float

    @property
    def session(self) -> str | None:
        return self.profile.get("session") if self.instance else None


_current: ContextVar[Caller | None] = ContextVar("room_caller", default=None)


def personal_reader(agent: str, instance: str | None, profile: dict[str, Any]) -> bool:
    """The answer of `privacy.reader`, taken from a profile already read: Duet always, DOT by its verified session."""
    if private_recipient(agent, None):
        return True
    return bool(instance) and private_recipient(agent, profile.get("session"))


async def collect_caller(agent: str, instance: str | None) -> Caller:
    """One read of the profile. A stale or foreign handle raises here, as the first read of the call did before."""
    profile = await instance_profile(agent, instance) if instance else {}
    await personal_keepers.refresh()
    return Caller(agent, instance, profile, personal_reader(agent, instance, profile), time.monotonic())


@contextmanager
def calling_as(caller: Caller) -> Iterator[Caller]:
    """Everything inside the block runs for this caller. The previous value comes back afterwards."""
    token = _current.set(caller)
    try:
        yield caller
    finally:
        _current.reset(token)


def current_caller() -> Caller | None:
    return _current.get()


def _held(agent: str, instance: str | None) -> Caller | None:
    caller = _current.get()
    return caller if caller is not None and (caller.agent, caller.instance) == (agent, instance) else None


async def caller_profile(agent: str, instance: str | None) -> dict[str, Any]:
    """The profile of this call without another query. Without a matching call the row is read."""
    if not instance:
        return {}
    caller = _held(agent, instance)
    if caller is not None and time.monotonic() - caller.read_at < FRESH_S:
        return dict(caller.profile)
    info = await instance_profile(agent, instance)
    if caller is not None:
        # The right to send stays as the call began.
        _current.set(replace(caller, profile=info, read_at=time.monotonic()))
    return dict(info)


async def caller_session(agent: str, instance: str | None) -> str | None:
    """The session bound to the handle, not the one a caller writes."""
    return (await caller_profile(agent, instance)).get("session") if instance else None


def renew_profile(agent: str, instance: str | None, info: dict[str, Any]) -> None:
    """A call that has just written the profile (a rules ack) reads on with the written value."""
    if (caller := _held(agent, instance)) is not None:
        _current.set(replace(caller, profile=dict(info), read_at=time.monotonic()))


def outdate_profile() -> None:
    """After a pause inside a call the row may have changed: the next read goes to the database."""
    if (caller := _current.get()) is not None:
        _current.set(replace(caller, read_at=float("-inf")))


def forget_caller(agent: str) -> None:
    """After a registration the handle and the profile may be new: the rest of the call reads the row."""
    caller = _current.get()
    if caller is not None and caller.agent == agent:
        _current.set(None)
