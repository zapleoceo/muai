"""Будильник Duet: адрес и ключ облачной задачи, один запуск без повтора.

Ключ шифрования выводится из PULT_MCP_KEY: он уже есть только у пульта и mcp, а общий
TOKEN_SECRET открыл бы mcp сессии почты и мессенджеров.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import SQLAlchemyError

from vera_shared import crypto
from vera_shared.db import console_secrets

log = logging.getLogger(__name__)

SECRET = "duet_wake"
AGENT = "claude-duet"
FIRE_URL = "https://api.anthropic.com/v1/claude_code/routines/{routine}/fire"
FIRE_HEADERS = {"anthropic-version": "2023-06-01",
                "anthropic-beta": "experimental-cc-routine-2026-04-01"}
_ROUTINE = re.compile(r"trig_[A-Za-z0-9]+")
ADDRESS = re.compile(
    r"(?:https://api\.anthropic\.com/v1/claude_code/routines/)?(trig_[A-Za-z0-9]{1,100})(?:/fire)?/?")
_KEY = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class WakeTarget:
    agent: str
    routine: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class WakeSetting:
    target: WakeTarget
    source: Literal["console", "server"]
    saved_at: datetime | None = None


class WakeKeyMissing(RuntimeError):
    """PULT_MCP_KEY не задан: сохранить ключ безопасно нельзя."""


def parse_wake_target(raw: str) -> WakeTarget | None:
    if not raw.strip():
        return None
    parts = [part.strip() for part in raw.split("|")]
    if len(parts) != 3 or not all(parts) or not _ROUTINE.fullmatch(parts[1]):
        raise ValueError("duet wake target must be agent|trig_id|token")
    return WakeTarget(*parts)


def sealing_secret() -> str:
    key = os.environ.get("PULT_MCP_KEY", "").strip()
    if not _KEY.fullmatch(key):
        raise WakeKeyMissing("PULT_MCP_KEY is not set (64 hex characters)")
    return f"duet-wake-v1:{key}"


def seal_target(target: WakeTarget) -> str:
    return crypto.encrypt("|".join((target.agent, target.routine, target.token)),
                          secret=sealing_secret())


def _server_setting() -> WakeSetting | None:
    try:
        target = parse_wake_target(os.environ.get("DUET_WAKE_ROUTINE", ""))
    except ValueError as exc:
        log.error("duet wake: DUET_WAKE_ROUTINE ignored: %s", exc)
        return None
    return WakeSetting(target, "server") if target else None


async def current_setting() -> WakeSetting | None:
    """Значение из пульта главнее DUET_WAKE_ROUTINE."""
    try:
        stored = await console_secrets.read(SECRET)
        if stored:
            target = parse_wake_target(crypto.decrypt(stored[0], secret=sealing_secret()))
            if target:
                return WakeSetting(target, "console", stored[1])
    except (InvalidToken, ValueError, WakeKeyMissing, SQLAlchemyError, OSError) as exc:
        log.error("duet wake: console value unavailable (%s), using the server one",
                  type(exc).__name__)
    return _server_setting()


async def fire(target: WakeTarget, text: str) -> int:
    """HTTP-код ответа. У API нет ключа идемпотентности, поэтому попытка всегда одна."""
    async with httpx.AsyncClient(timeout=30) as http:
        response = await http.post(
            FIRE_URL.format(routine=target.routine), json={"text": text},
            headers={**FIRE_HEADERS, "Authorization": f"Bearer {target.token}"})
    return response.status_code
