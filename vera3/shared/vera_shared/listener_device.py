"""Серверная привязка ноутбука со слушателем: чьей подписью пришло поручение.

Владелец подтверждает установку в Пульте (`dashboard.console.listener_devices`), и её
открытый ключ становится строкой `console_studio_items` с kind=`KIND`. Слушатель
подписывает этим ключом каждое поручение, шлюз сверяет подпись со строкой. Ни текст
поручения, ни поля тела на ответ «чьё устройство» не влияют.
"""
from __future__ import annotations

import hashlib
import re
import time
from datetime import UTC, datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item

KIND = "listener_device"
#: Подпись верна, установка подтверждена владельцем и не отключена.
TRUSTED = "trusted"
#: Подпись есть, но негодная, просроченная, чужая или от отключённой установки; либо
#: подписи нет, хотя установленный слушатель уже подписывал поручения.
REJECTED = "rejected"
#: Подписей ещё не было ни у одной установки: слушатель до обновления.
UNPAIRED = "unpaired"
#: Отметка в строке установки: с первой подписи неподписанному поручению веры нет.
SIGNS = "signs_commands"
FRESH_MS = 120_000
_HEADER = re.compile(r"([0-9a-f]{64})\.(\d{1,16})\.([0-9a-f]{128})")


def device_id(code: str) -> str:
    # Separate the approval code from the opaque UI key.
    return hashlib.sha256(("listener-v1:" + code).encode()).hexdigest()[:32]


def command_message(sent: int, body: bytes) -> bytes:
    """Что подписывает слушатель; префикс не даёт выдать сигнал присутствия за поручение."""
    return f"vera-listener-command/v1|{sent}|{hashlib.sha256(body).hexdigest()}".encode()


def _signer(header: str, body: bytes) -> str | None:
    match = _HEADER.fullmatch(header)
    if match is None or abs(time.time_ns() // 1_000_000 - int(match[2])) > FRESH_MS:
        return None
    public = bytes.fromhex(match[1])
    try:
        Ed25519PublicKey.from_public_bytes(public).verify(
            bytes.fromhex(match[3]), command_message(int(match[2]), body))
    except (InvalidSignature, ValueError):
        return None
    return device_id(hashlib.sha256(public).hexdigest()[:32])


async def command_device(header: str | None, body: bytes) -> dict[str, str]:
    """→ {"state": …} и `id` установки для доверенной подписи. Пишется в `source.device`."""
    async with get_session() as s:
        if header is None:
            rows = (await s.execute(select(Item.body).where(Item.kind == KIND))).scalars()
            return {"state": REJECTED if any(r.get(SIGNS) for r in rows) else UNPAIRED}
        uid = _signer(header, body)
        row = await s.get(Item, (KIND, uid), with_for_update=True) if uid else None
        if row is None or row.body.get("enabled") is not True:
            return {"state": REJECTED}
        if not row.body.get(SIGNS):
            row.body = {**row.body, SIGNS: datetime.now(UTC).isoformat()}
        return {"state": TRUSTED, "id": row.id}
