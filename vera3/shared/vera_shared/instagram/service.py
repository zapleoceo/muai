"""Single serialized session lifecycle; provider errors never expose credentials."""

from __future__ import annotations

import asyncio
import json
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


def _run(action: str, args: dict[str, Any]) -> dict:
    # Keep the Linux worker's POSIX lock out of console and hub imports on Windows.
    from vera_shared.instagram import store

    with store.locked():
        if action == "disconnect":
            store.save({"state": "new"})
            return public({"state": "new"})
        data = store.load()
        if action == "status":
            return public(data)
        if action != "login" and data.get("state") != "connected":
            return {"error": "Instagram needs owner login", **public(data)}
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
                store.save(data)
                return public(data)
            result = transport.execute(cl, data["settings"], action, args)
            data["settings"] = cl.get_settings()
            store.save(data)
            return result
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
            if state != "error" or action == "login":
                store.save(
                    {
                        "state": state,
                        "settings": cl.get_settings(),
                        "username": args.get("username", data.get("username")),
                    }
                )
            return {"error": HINTS[state], **public({"state": state})}


async def run(action: str, args: dict[str, Any] | None = None) -> dict:
    process = await asyncio.create_subprocess_exec(
        "/opt/instagram/bin/python",
        "-m",
        "vera_shared.instagram.worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    payload = json.dumps({"action": action, "args": args or {}}).encode()
    output, _ = await process.communicate(payload)
    if process.returncode:
        raise RuntimeError("Instagram runtime unavailable")
    return json.loads(output)
