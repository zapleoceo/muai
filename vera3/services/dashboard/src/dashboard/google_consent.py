"""Общая часть согласий Google (Gmail и Календарь): сессия владельца, подписанный state и PKCE.

state действует десять минут и только в браузере, который начал вход: проверочный код лежит в cookie.
Поколение в state сверяет вызывающий: по нему повтор и параллельный вход отличаются от первого.
"""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode

import httpx
from fastapi import Request, Response
from fastapi.responses import RedirectResponse

from dashboard import auth

CLIENT_ID = os.environ.get("GMAIL_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("GMAIL_CLIENT_SECRET", "")
REDIRECT_URI = os.environ.get("DASHBOARD_BASE_URL", "https://dima.veranda.my") + "/api/gmail/oauth/callback"
TOKEN_URL = "https://oauth2.googleapis.com/token"
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
GMAIL, CALENDAR = "gmailoauth", "calendaroauth"


@dataclass(frozen=True)
class Consent:
    generation: int
    subject: int  # строка gmail_accounts; 0 — вход не привязан к ящику
    verifier: str = field(repr=False)


def configured() -> bool:
    return bool(CLIENT_ID and CLIENT_SECRET)


def challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _cookie(kind: str) -> str:
    return f"__Host-vera_{kind}_pkce"


def start_consent(kind: str, scope: str, generation: int, subject: int = 0) -> RedirectResponse:
    """Экран Google. Прежние права к новому токену не добавляются."""
    verifier = secrets.token_urlsafe(48)
    proof = challenge(verifier)
    params = urlencode({
        "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI,
        "scope": scope, "access_type": "offline", "prompt": "select_account consent",
        "include_granted_scopes": "false",
        "state": auth.sign(f"{kind}:{int(time.time())}:{generation}:{subject}:{proof}"),
        "code_challenge": proof, "code_challenge_method": "S256",
    })
    response = RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + params, headers=HEADERS)
    response.set_cookie(_cookie(kind), verifier, max_age=auth.OAUTH_STATE_TTL_S,
                        secure=True, httponly=True, samesite="lax", path="/")
    return response


def read_consent(request: Request, kind: str) -> Consent | None:
    """Согласие из ответа Google. Без сессии владельца — 401, чужой или старый state — None."""
    auth.require_owner(request, request.cookies.get(auth.COOKIE_NAME))
    verifier = request.cookies.get(_cookie(kind), "")
    parts = (auth.read_signed(request.query_params.get("state")) or "").split(":")
    if len(parts) != 5 or parts[0] != kind or not verifier:
        return None
    if not secrets.compare_digest(parts[4], challenge(verifier)):
        return None
    if not 0 <= time.time() - int(parts[1]) <= auth.OAUTH_STATE_TTL_S:
        return None
    return Consent(int(parts[2]), int(parts[3]), verifier)


def forget_consent(response: Response, kind: str) -> None:
    response.delete_cookie(_cookie(kind), path="/", secure=True, httponly=True, samesite="lax")


async def exchange_code(client: httpx.AsyncClient, code: str, verifier: str) -> httpx.Response:
    return await client.post(TOKEN_URL, data={
        "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "redirect_uri": REDIRECT_URI,
    })


async def verified_email(client: httpx.AsyncClient, access: str) -> tuple[int, str | None]:
    """HTTP-статус Google и подтверждённый адрес, если он есть."""
    info = await client.get("https://openidconnect.googleapis.com/v1/userinfo",
                            headers={"Authorization": f"Bearer {access}"})
    profile = info.json() if info.status_code == 200 else None
    if not isinstance(profile, dict) or profile.get("email_verified") is not True:
        return info.status_code, None
    email = profile.get("email")
    return info.status_code, email if isinstance(email, str) and email else None
