"""Private Room registration for listener sessions and the Office executor."""
from __future__ import annotations

import hashlib
import os
import platform
import secrets
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from executor_state import StateFile, read_private, write_private
from room_env import require
from room_mcp_client import ToolError, call_tool

Call = Callable[[str, dict[str, Any]], dict[str, Any]]


class RegistrationError(RuntimeError):
    """Do not retry protected calls on a failed registration."""


class InstanceReplaced(RegistrationError):
    """Another client registered the same label, so this handle is dead."""


def save_and_ack(call: Call, instance: str, rules: Any, path: Path) -> None:
    if not isinstance(rules, dict) or not isinstance(rules.get("text"), str):
        raise RegistrationError("missing rules")
    data = rules["text"].encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    version = rules.get("version")
    if not data or type(version) is not int or version < 1 or digest != rules.get("sha256"):
        raise RegistrationError("invalid rules")
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise RegistrationError("saved rules changed")
    ack = call("room_rules_ack", {"instance": instance, "version": version, "sha256": digest})
    if ack.get("ok") is not True or ack.get("version") != version:
        raise RegistrationError("rules not acknowledged")


def checked_call(call: Call, name: str, args: dict[str, Any], path: Path) -> dict[str, Any]:
    result = call(name, args)
    if result.get("ok") is False and result.get("required") == "room_rules_ack":
        save_and_ack(call, args["instance"], result.get("rules"), path)
        result = call(name, args)
    if result.get("required") or result.get("ok") is False:
        raise RegistrationError("Room request refused, check registration")
    if result.get("rules_outdated") and result.get("rules"):
        try:
            save_and_ack(call, args["instance"], result["rules"], path)
        except (RegistrationError, ToolError, OSError) as exc:  # the answer itself is good
            print(f"rules not acknowledged: {type(exc).__name__}", file=sys.stderr)
    return result


def session_file(url: str, session: str, suffix: str) -> Path:
    key = hashlib.sha256(f"{url}\n{session}".encode()).hexdigest()
    root = Path.home() / ".vera" / "room-sessions"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root / f"{key}{suffix}"


def send_passport(call: Call, instance: str) -> dict[str, Any]:
    declared = {"declared": require("ROOM_EXECUTOR_MODEL")}
    if effort := os.getenv("ROOM_EXECUTOR_EFFORT"):
        declared["effort"] = effort
    report = call("room_executor_report", {
        "instance": instance,
        "model": declared,
        "hardware": {"name": platform.node() or None, "os": platform.system() or None},
        "plan": os.getenv("ROOM_EXECUTOR_PLAN") or None,
        "limits_source": "unknown",
    })
    receipt = report.get("passport_receipt") or {}
    if report.get("ok") is not True or receipt.get("recorded") is not True:
        raise RegistrationError("private passport was not confirmed")
    return receipt


def _journal(url: str, session: str) -> Path:
    return session_file(url, session, ".registration.json")


def bound_session(url: str, session: str) -> str:
    """The label that the server knows this listener by. It differs only after a lost reply."""
    return read_private(_journal(url, session)).get("session") or session


def recovery_key(url: str, session: str) -> str:
    """The private self-recovery key of this session. Made and saved before the first call that binds it,
    so a lost reply does not lose it. Only its sha256 is sent, except in the recovery call itself."""
    path = session_file(url, session, ".recovery.json")
    key = read_private(path).get("key")
    if isinstance(key, str) and len(key) >= 32:
        return key
    key = secrets.token_urlsafe(32)
    write_private(path, {"key": key})
    return key


def _register(call: Call, model: str, requested: str, session: str,
              resume: str | None, url: str = "") -> dict[str, Any]:
    name = (os.getenv("ROOM_EXECUTOR_LABEL") or session) if session == requested else session
    key = recovery_key(url, session)
    args = {"model": model, "label": name, "session": session,
            "recovery_sha256": hashlib.sha256(key.encode()).hexdigest()}
    if resume:
        try:
            return call("room_executor_register", {**args, "resume": resume})
        except ToolError as exc:
            if "stale_instance" not in str(exc):
                raise
    try:
        return call("room_executor_register", {**args, "resume": None} if not resume else args)
    except ToolError as exc:
        if "registration_conflict" not in str(exc):
            raise
    # The name is bound. Only our own key brings back our own instance; a foreign session stays refused.
    return call("room_executor_register", {**args, "recovery": key})


def _register_after_loss(call: Call, model: str, requested: str, resume: str | None,
                         journal: Path, url: str = "") -> dict[str, Any]:
    """The server binds a label to one handle for good. If our own reply was lost, so was the
    handle: continue under a new label. Without a lost reply the label belongs to someone else."""
    past = read_private(journal)
    session = past.get("session") or requested
    write_private(journal, {"session": session, "pending": True})
    try:
        return _register(call, model, requested, session, resume, url)
    except ToolError as exc:
        if "registration_conflict" not in str(exc):
            raise
        if past.get("pending") is not True:
            write_private(journal, {"session": session, "pending": False})
            raise
    session = f"{requested[:120]}-{secrets.token_hex(3)}"
    write_private(journal, {"session": session, "pending": True})
    return _register(call, model, requested, session, None, url)


def register_listener(url: str, token: str, session: str | None = None, *, recover: bool = False,
                      refuse: frozenset[str] = frozenset()) -> tuple[str, Path]:
    """recover: survive a lost registration reply, then read the label from bound_session.
    refuse: principals (lower case) that must not run a listener."""
    session = session or require("ROOM_EXECUTOR_SESSION")
    model = require("ROOM_EXECUTOR_MODEL")
    path = session_file(url, session, ".md")
    journal = _journal(url, session)

    def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return call_tool(url, token, name, args)

    with StateFile(session_file(url, session, ".json")) as state:
        resume = state.load()
        result = (_register_after_loss(call, model, session, resume, journal, url) if recover
                  else _register(call, model, session, session, resume, url))
        if result.get("ok") is not True or not result.get("instance"):
            raise RegistrationError("registration failed")
        instance = result["instance"]
        if key := result.get("recovery_key"):  # Our own key was withdrawn, the server made a new one.
            label = bound_session(url, session) if recover else session
            write_private(session_file(url, label, ".recovery.json"), {"key": key})
        state.save(instance)
        if recover:
            write_private(journal, {**read_private(journal), "pending": False})
        principal = result.get("principal")
        if refuse and (not isinstance(principal, str) or principal.casefold() in refuse):
            raise RegistrationError("this principal must not run a listener")
        save_and_ack(call, instance, result.get("rules"), path)
        if send_passport(call, instance).get("rules_version") != result["rules"]["version"]:
            raise RegistrationError("private passport was not confirmed")
        return instance, path
