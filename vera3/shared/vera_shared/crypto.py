"""Secret encryption at rest — Fernet AES.

Used to encrypt session-style secrets in the DB: Gmail OAuth refresh
tokens, Instagram sessionid, Telegram userbot session strings. These are
NOT LLM provider keys — Vera holds no LLM keys; all LLM calls go through
the broker. This module is the only crypto helper Vera needs.

Two formats: `enc1:<payload>` — key is sha256 of TOKEN_SECRET (or of the secret the
caller passes); `enc2:<version>:<payload>` — a storage key derived with HKDF. enc2 is
written only when TOKEN_STORAGE_KEY is set, both are always readable. Rotation: docs/security.md.

SECURITY: plaintext-bypass in `decrypt()` (for legacy Vera-2 migration) is
gated by env flag `ALLOW_PLAINTEXT_TOKENS=1`. Without the flag — refusal.
In prod the flag is NOT set; it exists only for one-off migration.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger(__name__)

ENCRYPTED_PREFIX = "enc1:"
STORAGE_PREFIX = "enc2:"
_STORAGE_PURPOSE = b"vera/token-storage"
_STORAGE_KEY = re.compile(r"([1-9][0-9]{0,3}):(\S{32,})")
_SEALED = re.compile(r"enc2:([1-9][0-9]{0,3}):(.+)", re.DOTALL)


class StorageKeyError(ValueError):
    """The storage keys of this process are missing or malformed: a setup fault, not a broken row."""


@dataclass(frozen=True)
class _StorageKey:
    version: int
    secret: str = field(repr=False)

    def fernet(self) -> Fernet:
        derived = HKDF(hashes.SHA256(), length=32, salt=None, info=_STORAGE_PURPOSE).derive(
            self.secret.encode("utf-8"))
        return Fernet(base64.urlsafe_b64encode(derived))


def _parse_storage_key(name: str, raw: str) -> _StorageKey | None:
    if not raw.strip():
        return None
    match = _STORAGE_KEY.fullmatch(raw.strip())
    if match is None:
        raise StorageKeyError(f"{name} must be <version>:<secret of at least 32 characters>")
    return _StorageKey(int(match[1]), match[2])


def _writing_key() -> _StorageKey | None:
    return _parse_storage_key("TOKEN_STORAGE_KEY", os.environ.get("TOKEN_STORAGE_KEY", ""))


def _reading_key(version: int) -> _StorageKey:
    current = _writing_key()
    other = _parse_storage_key("TOKEN_STORAGE_KEY_READ", os.environ.get("TOKEN_STORAGE_KEY_READ", ""))
    if current and other and current.version == other.version and current.secret != other.secret:
        raise StorageKeyError("TOKEN_STORAGE_KEY and TOKEN_STORAGE_KEY_READ share a version but differ")
    for key in (current, other):
        if key and key.version == version:
            return key
    raise StorageKeyError(f"Storage key version {version} is not set "
                          "(TOKEN_STORAGE_KEY / TOKEN_STORAGE_KEY_READ)")


def _fernet_from_secret(secret: str) -> Fernet:
    """Derive a Fernet key from an arbitrary secret string."""
    if not secret:
        raise ValueError("Empty TOKEN_SECRET — refusing to use weak encryption")
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    key = base64.urlsafe_b64encode(digest)
    return Fernet(key)


def token_secret() -> str:
    """Read TOKEN_SECRET from env. SESSION_SECRET is NOT a prod fallback."""
    secret = os.environ.get("TOKEN_SECRET", "").strip()
    if secret:
        return secret
    if os.environ.get("ALLOW_SESSION_SECRET_FALLBACK") == "1":
        return os.environ.get("SESSION_SECRET", "")
    return ""


def write_prefix() -> str:
    """How a value encrypted now, without an explicit secret, begins."""
    key = _writing_key()
    return f"{STORAGE_PREFIX}{key.version}:" if key else ENCRYPTED_PREFIX


def encrypt(plain: str, secret: str | None = None) -> str:
    """Encrypt a secret. An explicit `secret` always gives enc1, whatever the storage keys are."""
    if not secret and (key := _writing_key()):
        return write_prefix() + key.fernet().encrypt(plain.encode("utf-8")).decode("ascii")
    secret = secret or token_secret()
    if not secret:
        raise ValueError("No TOKEN_SECRET available")
    f = _fernet_from_secret(secret)
    encrypted = f.encrypt(plain.encode("utf-8")).decode("ascii")
    return f"{ENCRYPTED_PREFIX}{encrypted}"


def decrypt(stored: str, secret: str | None = None) -> str:
    """Decrypt a stored secret.

    Plaintext-bypass gated by env `ALLOW_PLAINTEXT_TOKENS=1`. Without the
    flag — refusal. Closes the "attacker with DB write-access drops in a
    plaintext value" vector."""
    if stored.startswith(STORAGE_PREFIX):
        return _open_sealed(stored, secret)
    if not stored.startswith(ENCRYPTED_PREFIX):
        if os.environ.get("ALLOW_PLAINTEXT_TOKENS") == "1":
            # DEBUG, не WARNING: длина секрета — слабый сигнал, а на INFO/WARNING
            # это шумит в проде, если флаг случайно оставлен включённым.
            log.debug("Plaintext secret in DB (legacy bypass active)")
            return stored
        raise InvalidToken(
            "Stored secret is not encrypted (no enc1: prefix). For a legacy "
            "migration set ALLOW_PLAINTEXT_TOKENS=1, otherwise the cipher is "
            "broken or the row was tampered with."
        )
    secret = secret or token_secret()
    if not secret:
        raise ValueError("No TOKEN_SECRET available")
    f = _fernet_from_secret(secret)
    payload = stored[len(ENCRYPTED_PREFIX):]
    try:
        return f.decrypt(payload.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        raise InvalidToken("The key does not open this enc1 value: another secret or a damaged row") from None


def _open_sealed(stored: str, secret: str | None) -> str:
    match = _SEALED.fullmatch(stored)
    if match is None or secret:
        raise InvalidToken("Damaged enc2 value" if match is None
                           else "enc2 value belongs to the storage key, not to the given secret")
    key = _reading_key(int(match[1]))
    try:
        return key.fernet().decrypt(match[2].encode("utf-8")).decode("utf-8")
    except InvalidToken:
        raise InvalidToken(f"Storage key version {key.version} does not open this value: "
                           "another secret under the same version or a damaged row") from None


def is_encrypted(stored: str) -> bool:
    return stored.startswith((ENCRYPTED_PREFIX, STORAGE_PREFIX))


def fingerprint(stored: str) -> str:
    """Mark of a stored ciphertext; it changes with every encryption (scripts/reencrypt_tokens.py)."""
    return hashlib.sha256(stored.encode()).hexdigest()[:24]
