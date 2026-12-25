"""Zalo Official Account. Только проверка доступа к сведениям об OA по запросу владельца."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import SQLAlchemyError
from vera_shared import crypto
from vera_shared.timeutil import utc_naive_now

from dashboard.console import connector_guard, secrets_repo

_SECRET = "zalo_oa"
_INFO = "https://openapi.zalo.me/v2.0/oa/getoa"
_TIMEOUT = 8
_LIFETIME = timedelta(hours=25)
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{20,4096}")


async def _probe(token: str) -> str:
    try:
        async with asyncio.timeout(_TIMEOUT), httpx.AsyncClient(
            timeout=_TIMEOUT, follow_redirects=False, trust_env=False,
        ) as client:
            response = await client.get(_INFO, headers={"access_token": token})
        if response.status_code in (401, 403):
            return "denied"
        if response.status_code != 200:
            return "unavailable"
        body = response.json()
    except (TimeoutError, httpx.TimeoutException):
        return "timeout"
    except (httpx.HTTPError, ValueError):
        return "unavailable"
    if not isinstance(body, dict) or type(body.get("error")) is not int:
        return "unavailable"
    if body["error"]:
        return "denied" if body["error"] in (-124, -204, -216) else "rejected"
    data = body.get("data")
    if not isinstance(data, dict) or not (data.get("oaid") or data.get("oa_id")):
        return "unavailable"
    return "verified"


@dataclass(frozen=True, repr=False)
class _Access:
    version: int
    state: str
    stored: bool = False
    token: str = ""
    since: datetime | None = None
    verified: datetime | None = None
    issue: str = ""

    def public(self) -> dict:
        return {"key": "zalo", "title": "Zalo", "personal": "unsupported",
                "state": self.state, "stored": self.stored, "version": self.version,
                "ready": bool(crypto.token_secret()), "issue": self.issue,
                "last_seen": self.verified.replace(tzinfo=UTC).isoformat() if self.verified else None}


async def _access() -> _Access:
    version, encrypted, verified = await secrets_repo.secret_snapshot(_SECRET)
    if not encrypted or not verified:
        return _Access(version, "inactive" if version else "new")
    try:
        saved = json.loads(crypto.decrypt(encrypted))
        since = datetime.fromisoformat(saved["since"])
        token, issue = saved["token"], saved["issue"]
    except (InvalidToken, TypeError, KeyError, ValueError):
        return _Access(version, "unknown", stored=True)
    now = utc_naive_now()
    # Дата выдачи известна только Zalo. После 25 ч даже свежий при вводе токен уже истёк.
    if now >= since + _LIFETIME or issue == "denied":
        state = "expired"
    elif issue:
        state = "error"
    elif now - verified >= timedelta(minutes=5):
        state = "stale"
    else:
        state = "connected"
    return _Access(version, state, bool(token), token, since, verified, issue)


async def zalo_summary() -> dict:
    """Обновление списка не вызывает Zalo и не меняет доступ."""
    try:
        return (await _access()).public()
    except SQLAlchemyError as exc:
        connector_guard.report("zalo", exc)
        return {"key": "zalo", "title": "Zalo", "state": "unknown", "personal": "unsupported"}


async def change_oa(action: str, body: dict) -> str:
    access = await _access()
    version = body.get("version")
    if type(version) is not int or version != access.version:
        return "conflict"
    if action == "revoke":
        if body.get("confirmed") is not True:
            return "confirm"
        return "revoked" if await secrets_repo.clear_if(_SECRET, version) else "conflict"
    if not crypto.token_secret():
        return "setup"
    if action == "connect":
        raw = body.get("token")
        token = raw.strip() if isinstance(raw, str) else ""
        if not _TOKEN.fullmatch(token):
            return "format"
        if token == access.token and access.state == "expired":
            return "renew"
    elif action == "check":
        if not access.token or access.state == "expired":
            return "renew"
        token = access.token
    else:
        return "invalid"
    outcome = await _probe(token)
    if outcome != "verified" and action == "connect":
        # Отказ при замене не ломает действующее подключение.
        return outcome
    now = utc_naive_now()
    since = access.since if token == access.token and access.since else now
    verified = now if outcome == "verified" else access.verified
    data = {"token": "" if outcome == "denied" else token,
            "since": since.isoformat(), "issue": "" if outcome == "verified" else outcome}
    if not verified or not await secrets_repo.write_if(
        _SECRET, crypto.encrypt(json.dumps(data)), verified, version,
    ):
        return "conflict"
    return outcome
