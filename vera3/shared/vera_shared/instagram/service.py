"""Single serialized session lifecycle; provider errors never expose credentials."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any

from vera_shared.instagram import client, transport

HINTS = {
    "challenge": "Откройте Instagram и пройдите проверку, затем повторите вход в Пульте.",
    "two_factor": "Введите код подтверждения Instagram и повторите вход.",
    "expired": "Войдите в Instagram заново в Пульте.",
    "error": "Instagram не подтвердил операцию. Проверьте результат перед повтором.",
}


def public(data: dict) -> dict:
    state = data.get("state", "new")
    return {"state": state, "linked": state == "connected", "hint": HINTS.get(state, "")}


async def login(args: dict[str, str]) -> dict:
    from vera_shared.instagram.repo import ensure_connector

    result = await run("login", args)
    if result.get("state") != "connected" or result.get("linked") is not True or "error" in result:
        return result
    try:
        hint = await ensure_connector()
    except Exception:
        # The session has already been saved. Do not ask the owner to resubmit credentials.
        hint = "Вход выполнен. Не удалось зарегистрировать Instagram в Хабе."
    return {**result, "hint": hint} if hint else result


def _run(action: str, args: dict[str, Any], data: dict) -> tuple[dict, dict | None]:
    """Return a public result and an optional private session update over the local pipe."""
    if action == "disconnect":
        return public({"state": "new"}), {"state": "new"}
    if action == "status":
        return public(data), None
    if action != "login" and data.get("state") != "connected":
        return {"error": "Instagram needs owner login", **public(data)}, None
    settings = data.get("settings")
    if action == "login" and args.get("username") != data.get("username"):
        settings = None
    cl = client.build(settings)
    try:
        if action == "login":
            if not cl.login(
                args["username"], args["password"], verification_code=args.get("code", "")
            ):
                raise ValueError("Login was not confirmed")
            data = {
                "state": "connected",
                "settings": cl.get_settings(),
                "username": args["username"],
            }
            return public(data), data
        result = transport.execute(cl, data["settings"], action, args)
        data["settings"] = cl.get_settings()
        return result, data
    except Exception as exc:
        name = type(exc).__name__
        state = (
            "challenge"
            if isinstance(exc, client.OwnerChallenge)
            or "Challenge" in name
            or "Checkpoint" in name
            else "two_factor"
            if "TwoFactor" in name
            else "expired"
            if "LoginRequired" in name
            else "error"
        )
        updated = None
        if state != "error" or action == "login":
            updated = {
                "state": state,
                "settings": cl.get_settings(),
                "username": args.get("username", data.get("username")),
            }
        return {"error": HINTS[state], **public({"state": state})}, updated


async def run(action: str, args: dict[str, Any] | None = None) -> dict:
    process = await asyncio.create_subprocess_exec(
        "/opt/instagram/bin/python",
        "-m",
        "vera_shared.instagram.worker",
        env={"PYTHONUTF8": "1"},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        # Only the parent holds the Hub key. Import POSIX storage after runtime startup.
        from vera_shared.instagram import store

        async with store.locked():
            session = {} if action == "disconnect" else store.load()
            if action == "status":
                session = {"state": session.get("state", "new")}
            payload = json.dumps({"action": action, "args": args or {}, "session": session}).encode()
            output, _ = await process.communicate(payload)
            if process.returncode:
                raise RuntimeError("Instagram runtime unavailable")
            reply = json.loads(output)
            if reply["session"] is not None:
                store.save(reply["session"])
            return reply["result"]
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
