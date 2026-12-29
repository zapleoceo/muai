"""Будильник Duet из пульта: сохранить адрес и ключ, проверить вызовом. Наружу — только статус."""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel
from vera_shared import duet_wake
from vera_shared.timeutil import utc_naive_now

from dashboard.console import secrets_repo

CHECK_TEXT = "проверка"
_ADDRESS = re.compile(
    r"(?:https://api\.anthropic\.com/v1/claude_code/routines/)?(trig_[A-Za-z0-9]{1,100})(?:/fire)?/?")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,500}")
_log = logging.getLogger(__name__)

# текст ответа Anthropic сюда не попадает
REFUSALS: dict[str, tuple[int, str]] = {
    "address": (422, "Это не похоже на адрес вызова: скопируй его целиком со страницы задачи."),
    "token": (422, "Это не похоже на ключ: вставь его целиком, без пробелов и кавычек."),
    "no_key": (503, "На сервере не задан PULT_MCP_KEY, поэтому ключ не сохранён."),
    "conflict": (409, "Пока сохраняли, настройку изменили в другом окне. Обнови страницу и повтори."),
    "empty": (409, "Сначала сохрани адрес и ключ."),
    "denied": (422, "Ключ не подошёл: он неверный или отозван. Создай новый и сохрани."),
    "missing": (422, "Задача по этому адресу не найдена. Проверь адрес."),
    "limit": (429, "Слишком много запусков. Подожди и повтори проверку."),
    "failed": (502, "Вызов не принят. Повтори проверку позже."),
    "unknown": (504, "Ответа нет, вызов мог пройти. Посмотри, появился ли новый чат, прежде чем повторять."),
}
_BY_STATUS = {401: "denied", 403: "denied", 404: "missing", 429: "limit"}


class WakeRefused(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.status, self.message = REFUSALS[code]


class WakeStatus(BaseModel):
    """Ключа здесь нет никогда."""
    connected: bool
    source: Literal["console", "server"] | None = None
    saved_at: datetime | None = None


async def status(*, secret: str = duet_wake.SECRET) -> WakeStatus:
    setting = await duet_wake.current_setting(secret=secret)
    if setting is None:
        return WakeStatus(connected=False)
    return WakeStatus(connected=True, source=setting.source, saved_at=setting.saved_at)


def _matched(pattern: re.Pattern[str], raw: Any, refusal: str) -> re.Match[str]:
    found = pattern.fullmatch(raw.strip()) if isinstance(raw, str) else None
    if found is None:
        raise WakeRefused(refusal)
    return found


async def save(address: Any, token: Any, *, secret: str = duet_wake.SECRET,
               agent: str = duet_wake.AGENT) -> WakeStatus:
    target = duet_wake.WakeTarget(
        agent, _matched(_ADDRESS, address, "address")[1], _matched(_TOKEN, token, "token")[0])
    try:
        sealed = duet_wake.seal_target(target)
    except duet_wake.WakeKeyMissing:
        raise WakeRefused("no_key") from None
    seen = await secrets_repo.generation(secret)
    if not await secrets_repo.write_if(secret, sealed, utc_naive_now(), seen):
        raise WakeRefused("conflict")
    _log.info("duet wake target saved from the console")
    return await status(secret=secret)


async def check(*, secret: str = duet_wake.SECRET) -> None:
    setting = await duet_wake.current_setting(secret=secret)
    if setting is None:
        raise WakeRefused("empty")
    try:
        code = await duet_wake.fire(setting.target, CHECK_TEXT)
    except httpx.HTTPError as exc:
        _log.warning("duet wake check: outcome unknown reason=%s", type(exc).__name__)
        raise WakeRefused("unknown") from None
    if not 200 <= code < 300:
        _log.warning("duet wake check: refused status=%s", code)
        raise WakeRefused(_BY_STATUS.get(code, "failed"))
