"""RSA keys stay on the server. Only the SPKI public key leaves the console."""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.fernet import InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException, Request
from vera_shared import crypto
from vera_shared.timeutil import utc_naive_now

from dashboard.console import secrets_repo
from dashboard.console.finance import bybit
from dashboard.console.studio_team import state as st

SECRET = "finance_bybit_rsa"
_UNAVAILABLE = "Не удалось открыть настройки Bybit. Проверьте ключ шифрования сервера."
_CONFLICT = "Настройки Bybit изменились. Обновите страницу."
_KEY = re.compile(r"[A-Za-z0-9_-]{8,128}")


def _new_pem() -> str:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()).decode("ascii")


def _public(pem: str) -> str:
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size != 2048:
        raise ValueError
    return key.public_key().public_bytes(serialization.Encoding.PEM,
                                         serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")


async def _read() -> tuple[str, str] | None:
    row = await secrets_repo.read(SECRET)
    if row is None:
        return None
    try:
        if not row[0].startswith(crypto.ENCRYPTED_PREFIX):
            raise ValueError
        record = json.loads(crypto.decrypt(row[0]))
        key, pem = record["api_key"], record["private_key"]
        if not isinstance(key, str) or (key and not _KEY.fullmatch(key)) or not isinstance(pem, str):
            raise ValueError
        return key, pem
    except (InvalidToken, ValueError, TypeError, KeyError):
        raise HTTPException(503, _UNAVAILABLE) from None


async def _write(key: str, pem: str, generation: int) -> bool:
    encoded = crypto.encrypt(json.dumps({"api_key": key, "private_key": pem}))
    return await secrets_repo.write_if(SECRET, encoded, utc_naive_now(), generation)


def _check_setup() -> None:
    if bybit.configured():
        raise HTTPException(409, "Bybit уже подключён через настройки сервера.")
    if not crypto.token_secret():
        raise HTTPException(503, _UNAVAILABLE)


async def prepare() -> dict:
    _check_setup()
    existing = await _read()
    if not existing:
        # Serialize first-time preparation across workers. A concurrent setup
        # outside Studio is still protected by secrets_repo's generation check.
        async with st.atomic():
            generation = await secrets_repo.generation(SECRET)
            existing = await _read()
            if not existing:
                pem = await asyncio.to_thread(_new_pem)
                await _write("", pem, generation)
                existing = await _read()
                if not existing:
                    raise HTTPException(409, _CONFLICT)
    try:
        return {"public_key": await asyncio.to_thread(_public, existing[1])}
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise HTTPException(503, _UNAVAILABLE) from None


async def connect(request: Request) -> dict:
    _check_setup()
    # Never echo wrong inputs (including a pasted private key) in validation errors.
    try:
        body = await request.json()
    except ValueError:
        body = None
    key = body.get("api_key") if isinstance(body, dict) and set(body) == {"api_key"} else None
    if not isinstance(key, str) or not _KEY.fullmatch(key.strip()):
        raise HTTPException(422, "Вставьте только идентификатор API Key, выданный Bybit.")
    key = key.strip()
    generation = await secrets_repo.generation(SECRET)
    existing = await _read()
    if not existing:
        raise HTTPException(409, "Сначала создайте открытый ключ для Bybit.")
    pem = existing[1]
    with bybit.credentials(key, pem):
        result = await bybit.snapshot(0, 0)  # Portfolio only. Do not retrieve or import transactions here.
    if not result["configured"]:
        raise HTTPException(503, _UNAVAILABLE)
    if result["total_usd"] is None:
        raise HTTPException(502, "Bybit не подтвердил чтение баланса. Проверьте API Key и права чтения.")
    if not await _write(key, pem, generation):
        raise HTTPException(409, _CONFLICT)
    return {"configured": True, "scope": result["scope"]}


@asynccontextmanager
async def active(*, optional: bool = False) -> AsyncIterator[None]:
    if bybit.configured():
        yield
        return
    try:
        existing = await _read()
    except HTTPException:
        if not optional:
            raise
        # An unavailable exchange must not block normal journal entries.
        existing = None
    if existing and existing[0]:
        with bybit.credentials(*existing):
            yield
    else:
        yield


async def settings(request: Request) -> AsyncIterator[None]:
    async with active(optional="/bybit/" not in request.url.path):
        yield
