"""Single serialized session lifecycle; provider errors never expose credentials."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import suppress
from typing import Any

from vera_shared.instagram import client, transport

log = logging.getLogger(__name__)

HINTS = {
    "challenge": "Instagram просит проверку. Пройдите её на instagram.com и вставьте cookies снова.",
    "expired": "Instagram закрыл этот вход. Вставьте свежие cookies.",
    "refused": "Instagram не принял cookies. Скопируйте sessionid заново и повторите.",
    "error": "Instagram не подтвердил операцию. Проверьте результат перед повтором.",
}
_SESSION = re.compile(r"(?:sessionid.*?|^\W*)(\d+(?:%3A|:)[\w%:.-]{20,})", re.DOTALL)


def session_id(text: str) -> str:
    """Найти `sessionid`: вставляют его само, строку cookies или выгрузку расширения."""
    with suppress(ValueError, TypeError, AttributeError):
        rows = json.loads(text)
        if isinstance(rows, list):
            text = next((str(row["value"]) for row in rows if row.get("name") == "sessionid"), "")
    found = _SESSION.search(text)
    return found[1].replace(":", "%3A") if found else ""


def public(data: dict) -> dict:
    state = data.get("state", "new")
    if state != "connected" and state not in HINTS:
        state = "new"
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
    if action == "login":
        # Устройство остаётся прежним, пока подключают тот же аккаунт.
        known = ((settings or {}).get("authorization_data") or {}).get("ds_user_id")
        settings = settings if known and args["sessionid"].startswith(f"{known}%3A") else None
    cl = client.build(settings)
    try:
        if action == "login":
            cl.login_by_sessionid(args["sessionid"])
            fresh = {"state": "connected", "settings": cl.get_settings()}
            # Имя профиля читается и без полного входа: вход подтверждает чтение постов.
            transport.execute(cl, fresh["settings"], "posts", {"amount": 1})
            return public(fresh), fresh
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
            else "refused"
            if action == "login"
            else "expired"
            if "LoginRequired" in name
            else "error"
        )
        updated = None
        if action == "login":
            # Неудачная попытка не стирает работающее подключение.
            updated = None if data.get("state") == "connected" else {**data, "state": state}
        elif state != "error":
            updated = {"state": state, "settings": cl.get_settings()}
        return {"error": HINTS[state], "reason": name, **public({"state": state})}, updated


def _prepare(action: str, args: dict[str, Any], *, locked: bool) -> dict[str, Any]:
    # Keep the isolated Instagram worker limited to transport dependencies.
    from vera_shared import outgoing_editor, outgoing_format

    field = "caption" if action == "publish_photo" else "text"
    text = args.get(field)
    if not isinstance(text, str):
        raise ValueError("Invalid Instagram text")
    if not text and field == "caption":
        return args
    outgoing_format.require_linkless(text)
    prepared = text if locked else outgoing_editor.prepare(
        text, channel="instagram", audience="external" if action == "send_message" else "public",
        purpose="post" if field == "caption" else "reply")
    if prepared != text:
        outgoing_format.require_linkless(prepared)
    if not prepared.strip():
        raise ValueError("Empty Instagram text")
    return {**args, field: prepared}


async def run(action: str, args: dict[str, Any] | None = None, *, locked: bool = False) -> dict:
    if action in {"publish_photo", "reply_comment", "send_message"}:
        try:
            args = _prepare(action, args or {}, locked=locked)
        except ValueError:
            return {"error": "Проверьте текст Instagram. Для ссылки в этом инструменте нет отдельного поля."}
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
            result = reply["result"]
            if reason := result.pop("reason", None):
                log.warning("instagram %s: %s", action, reason)
            return result
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
