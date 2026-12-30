"""Anonymous process presence and separate, opt-in device identity."""
from __future__ import annotations

import email.utils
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
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

if TYPE_CHECKING:
    from vera_listener.config import Config
    from vera_listener.status import Status

log = logging.getLogger("listener.device")

ENDPOINT = "https://my.zapleo.com/listener/signal"
VERSION = "0.2.1"
#: Сколько сервер терпит расхождение часов у подписи поручения
#: (`vera_shared.listener_device.FRESH_MS`); больше — подпись отвергается.
CLOCK_LIMIT_S = 120.0
#: Имена неисправностей в `Status.problems`.
KEY_PROBLEM = "device_key"
CLOCK_PROBLEM = "clock"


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
        raw_private = Ed25519PrivateKey.generate().private_bytes_raw()
        protected = _protect(raw_private, read=False)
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


def clock_skew_s(date_header: object, now: float | None = None) -> float | None:
    """На сколько секунд часы ноутбука впереди сервера (по `Date` ответа). Нет даты — None."""
    if not isinstance(date_header, str) or not date_header.strip():
        return None
    try:
        server = email.utils.parsedate_to_datetime(date_header)
    except (TypeError, ValueError, IndexError):
        return None
    if server.tzinfo is None:
        return None
    return (time.time() if now is None else now) - server.timestamp()


def clock_problem(skew_s: float | None) -> str | None:
    """Понятная причина, если часы разошлись сильнее, чем сервер терпит у подписи."""
    if skew_s is None or abs(skew_s) <= CLOCK_LIMIT_S:
        return None
    side = "спешат" if skew_s > 0 else "отстают"
    return (f"часы ноутбука {side} на {abs(skew_s):.0f} с "
            f"(сервер терпит {CLOCK_LIMIT_S:.0f} с): подпись поручений не принимается, "
            "включите синхронизацию времени")


def key_problem(error: BaseException) -> str:
    """Причина для состояния слушателя. Только тип ошибки: ни байтов, ни пути ключа."""
    return (f"ключ установки не читается ({type(error).__name__}): "
            "поручения уходят без подписи и не считаются вашими")


def _presence(config: Config) -> str | None:
    """Send no identity or payload. Never follow a redirect with gateway credentials.

    → заголовок `Date` ответа, для проверки часов."""
    url = urllib.parse.urlsplit(config.gateway_url)
    auth = config.gateway_auth
    if not auth or url.scheme != "https" or not url.hostname or url.username:
        return None
    connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=8)
    try:
        connection.request("POST", url.path.rstrip("/") + "/v1/voice/status", body=b"",
                           headers={**auth, "User-Agent": f"VeraListener/{VERSION}"})
        response = connection.getresponse()
        date = response.getheader("Date")
        response.close()
        return date if isinstance(date, str) else None
    finally:
        connection.close()


def _signal(key: Ed25519PrivateKey) -> str | None:
    """→ заголовок `Date`. И у отказа тоже: сбитые часы сервер отвергает 403."""
    req = urllib.request.Request(
        ENDPOINT, data=json.dumps(signed_signal(key)).encode(),
        headers={"User-Agent": f"VeraListener/{VERSION}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as response:
            headers = getattr(response, "headers", None)
    except urllib.error.HTTPError as e:
        headers = e.headers
        e.close()
    date = headers.get("Date") if headers is not None else None
    return date if isinstance(date, str) else None


def report(root: Path, stop: threading.Event, config: Config | None = None, *,
           status: Status | None = None) -> None:
    """Раз в 90 с: присутствие, проверка ключа установки и часов → `status.problems`."""
    def note(name: str, reason: str | None) -> None:
        if status is not None:
            status.note_problem(name, reason)

    while not stop.is_set():
        try:
            key = identity(root)
        except Exception as e:                              # noqa: BLE001
            # Не заменяем ключ сами (подтверждение владельца привязано к нему), но
            # говорим об этом в состоянии, а не одной строкой журнала.
            note(KEY_PROBLEM, key_problem(e))
            stop.wait(90)
            continue
        note(KEY_PROBLEM, None)
        try:
            date = None
            if key is None and config is not None:
                date = _presence(config)
            elif key is not None:
                date = _signal(key)
            skew = clock_skew_s(date)
            if skew is not None:
                note(CLOCK_PROBLEM, clock_problem(skew))
        except Exception:
            # A locked profile or unavailable console must never interrupt capture.
            pass
        stop.wait(90)
