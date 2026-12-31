"""Облачные исполнители из пульта: добавить, проверить вызовом, убрать. Ключ наружу не выходит."""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import Any

import httpx
from cryptography.fernet import InvalidToken
from pydantic import BaseModel
from vera_shared import duet_wake
from vera_shared.office import cloud_launchers
from vera_shared.office.cloud_launchers import KINDS, SECRET, Launcher
from vera_shared.timeutil import utc_naive_now

from dashboard.console import secrets_repo
from dashboard.console.duet_wake_setup import (
    BY_STATUS,
    CHECK_TEXT,
    TOKEN,
    WakeRefused,
    matched,
)

_NAME = re.compile(r"[^\W_][\w .()-]{0,39}")
_log = logging.getLogger(__name__)


class LauncherView(BaseModel):
    """Ключа и адреса здесь нет никогда."""
    name: str
    kind: str
    saved_at: str


class LaunchersView(BaseModel):
    launchers: list[LauncherView]
    kinds: dict[str, str]


async def view() -> LaunchersView:
    return LaunchersView(
        launchers=[LauncherView(name=item.name, kind=item.kind, saved_at=item.saved_at)
                   for item in await cloud_launchers.load()],
        kinds={key: kind.title for key, kind in KINDS.items()})


async def _change(edit: Callable[[list[Launcher]], list[Launcher]]) -> LaunchersView:
    """Записи лежат одним значением: вторая вкладка чужую правку не затирает."""
    seen, value, _ = await secrets_repo.secret_snapshot(SECRET)
    try:
        sealed = cloud_launchers.seal(edit(cloud_launchers.unseal(value) if value else []))
    except (duet_wake.WakeKeyMissing, InvalidToken):
        raise WakeRefused("no_key") from None
    if not await secrets_repo.write_if(SECRET, sealed, utc_naive_now(), seen):
        raise WakeRefused("conflict")
    return await view()


async def save(name: Any, kind: Any, address: Any, token: Any) -> LaunchersView:
    if not isinstance(kind, str) or kind not in KINDS:
        raise WakeRefused("kind")
    item = Launcher(
        name=matched(_NAME, name, "name")[0], kind=kind,
        address=matched(KINDS[kind].address, address, "address")[1],
        token=matched(TOKEN, token, "token")[0], saved_at=utc_naive_now().isoformat())
    result = await _change(lambda saved: [old for old in saved if old.name != item.name] + [item])
    _log.info("cloud launcher saved from the console kind=%s", kind)
    return result


async def remove(name: Any) -> LaunchersView:
    return await _change(lambda saved: [old for old in saved if old.name != name])


async def check(name: Any) -> None:
    item = next((item for item in await cloud_launchers.load() if item.name == name), None)
    if item is None:
        raise WakeRefused("empty")
    try:
        code = (await cloud_launchers.fire(item, CHECK_TEXT)).code
    except httpx.HTTPError as exc:
        _log.warning("cloud launcher check: outcome unknown reason=%s", type(exc).__name__)
        raise WakeRefused("unknown") from None
    if not 200 <= code < 300:
        _log.warning("cloud launcher check: refused status=%s", code)
        raise WakeRefused(BY_STATUS.get(code, "failed"))
