"""Anonymous process presence and separate, opt-in device identity."""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import platform
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

if TYPE_CHECKING:
    from vera_listener.config import Config

log = logging.getLogger("listener.device")

ENDPOINT = "https://my.zapleo.com/listener/signal"
VERSION = "0.1.4"


def _protect(raw: bytes, *, read: bool) -> bytes:
    if sys.platform != "win32":
        return raw
    import win32crypt

    if read:
        return win32crypt.CryptUnprotectData(raw, None, None, None, 1)[1]
    return win32crypt.CryptProtectData(raw, "Listener", None, None, None, 1)


def identity(root: Path, *, create: bool = False) -> Ed25519PrivateKey | None:
    path = root / "device-v1.bin"
    if create and not path.exists():
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        secret = Ed25519PrivateKey.generate().private_bytes_raw()
        protected = _protect(secret, read=False)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(protected)
    if not path.exists():
        return None
    return Ed25519PrivateKey.from_private_bytes(_protect(path.read_bytes(), read=True))


def approval_code(root: Path) -> str:
    key = identity(root, create=True)
    assert key is not None
    digest = hashlib.sha256(key.public_key().public_bytes_raw()).hexdigest()[:32]
    return "-".join(digest[i:i + 4] for i in range(0, len(digest), 4))


def signed_signal(key: Ed25519PrivateKey) -> dict:
    sent = time.time_ns() // 1_000_000
    system = platform.system()
    # Do not send the host name, hardware IDs or the free-form kernel build string.
    version = platform.version() if system == "Windows" else platform.release()
    release = re.match(r"[0-9.]{1,24}", version)[0]
    message = f"vera-listener/v1|{sent}|{system}|{release}|{VERSION}"
    return {"sent": sent, "system": system, "release": release, "client": VERSION,
            "public": key.public_key().public_bytes_raw().hex(),
            "signature": key.sign(message.encode("ascii")).hex()}


def command_proof(root: Path, body: bytes) -> dict[str, str]:
    """Заголовок с подписью тела поручения. Ключа нет или он не читается — без подписи.

    Сервер верит установке только по этой подписи; что считать подтверждённым, решает он."""
    try:
        key = identity(root)
    except Exception as e:                                  # noqa: BLE001
        log.warning("ключ установки не читается (%s) — поручение уйдёт без подписи",
                    type(e).__name__)
        return {}
    if key is None:
        return {}
    sent = time.time_ns() // 1_000_000
    message = f"vera-listener-command/v1|{sent}|{hashlib.sha256(body).hexdigest()}"
    return {"X-Listener-Device": f"{key.public_key().public_bytes_raw().hex()}.{sent}."
                                 f"{key.sign(message.encode('ascii')).hex()}"}


def _presence(config: Config) -> None:
    """Send no identity or payload. Never follow a redirect with gateway credentials."""
    url = urllib.parse.urlsplit(config.gateway_url)
    if not config.internal_secret or url.scheme != "https" or not url.hostname or url.username:
        return
    connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=8)
    try:
        connection.request("POST", url.path.rstrip("/") + "/v1/voice/status", body=b"",
                           headers={"X-Internal-Secret": config.internal_secret,
                                    "User-Agent": f"VeraListener/{VERSION}"})
        connection.getresponse().close()
    finally:
        connection.close()


def report(root: Path, stop: threading.Event, config: Config | None = None) -> None:
    while not stop.is_set():
        try:
            key = identity(root)
            if key is None and config is not None:
                _presence(config)
            elif key is not None:
                req = urllib.request.Request(
                    ENDPOINT, data=json.dumps(signed_signal(key)).encode(),
                    headers={"User-Agent": f"VeraListener/{VERSION}", "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=8):
                    pass
        except Exception:
            # A locked profile or unavailable console must never interrupt capture.
            pass
        stop.wait(90)
