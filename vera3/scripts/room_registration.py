"""Private Room registration for listener sessions and the Office executor."""
from __future__ import annotations

import hashlib
import os
import platform
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from executor_state import StateFile
from room_env import require
from room_mcp_client import ToolError, call_tool

Call = Callable[[str, dict[str, Any]], dict[str, Any]]


class RegistrationError(RuntimeError):
    """Do not retry protected calls on a failed registration."""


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


def register_listener(url: str, token: str, session: str | None = None) -> tuple[str, Path]:
    session = session or require("ROOM_EXECUTOR_SESSION")
    model = require("ROOM_EXECUTOR_MODEL")
    path = session_file(url, session, ".md")

    def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        return call_tool(url, token, name, args)

    with StateFile(session_file(url, session, ".json")) as state:
        args = {"model": model, "label": os.getenv("ROOM_EXECUTOR_LABEL") or session, "session": session}
        resume = state.load()
        try:
            result = call("room_executor_register", {**args, "resume": resume})
        except ToolError as exc:
            if not resume or "stale_instance" not in str(exc):
                raise
            result = call("room_executor_register", args)
        if result.get("ok") is not True or not result.get("instance"):
            raise RegistrationError("registration failed")
        instance = result["instance"]
        state.save(instance)
        save_and_ack(call, instance, result.get("rules"), path)
        if send_passport(call, instance).get("rules_version") != result["rules"]["version"]:
            raise RegistrationError("private passport was not confirmed")
        return instance, path
