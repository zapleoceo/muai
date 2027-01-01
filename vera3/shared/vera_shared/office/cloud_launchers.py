"""Облачные исполнители: одна запись на подписку (имя, вид, адрес запуска, ключ), код общий.

Новый поставщик с запуском по HTTP — новая строка в KINDS. Записи лежат одним зашифрованным
списком; ключ шифрования тот же, что у будильника Duet.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field

import httpx
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import SQLAlchemyError

from vera_shared import crypto, duet_wake
from vera_shared.db import console_secrets

log = logging.getLogger(__name__)
SECRET = "office_cloud"


@dataclass(frozen=True)
class Kind:
    title: str
    agent: str
    """Имя в Офисе: под ним сессия входит и берёт карточку."""
    address: re.Pattern[str]
    url: str
    headers: dict[str, str]
    session_field: str
    session: re.Pattern[str]
    link: str
    text_field: str = "text"
    key_header: tuple[str, str] = ("Authorization", "Bearer ")
    """Заголовок ключа и то, что стоит перед ключом."""
    timeout: float = 30


KINDS = {
    "claude": Kind(
        title="Claude", agent="claude-cloud", address=duet_wake.ADDRESS,
        url=duet_wake.FIRE_URL.replace("{routine}", "{address}"), headers=duet_wake.FIRE_HEADERS,
        session_field="claude_code_session_id", session=re.compile(r"session_[A-Za-z0-9]{1,100}"),
        link="https://claude.ai/code/{session}"),
    # Сессию запускает AIbroker; пока среда в нём не задана, он отвечает 503.
    "codex": Kind(
        title="Codex", agent="codex-cloud",
        address=re.compile(r"(?:https://)?(aib\.zapleo\.com)(?:/v1/agent/cloud-launches)?/?"),
        url="https://{address}/v1/agent/cloud-launches", headers={},
        session_field="thread_id", session=re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}"),
        link="{session}", text_field="card_id", key_header=("X-Project-Key", ""), timeout=50),
}
CLOUD_AGENTS = frozenset(kind.agent for kind in KINDS.values())


@dataclass(frozen=True)
class Launcher:
    name: str
    kind: str
    address: str
    token: str = field(repr=False)
    saved_at: str = ""


@dataclass(frozen=True)
class Reply:
    code: int
    session: str | None = None


def seal(launchers: list[Launcher]) -> str:
    return crypto.encrypt(json.dumps([asdict(item) for item in launchers], ensure_ascii=False),
                          secret=duet_wake.sealing_secret())


def unseal(value: str) -> list[Launcher]:
    return [Launcher(**item) for item in json.loads(
        crypto.decrypt(value, secret=duet_wake.sealing_secret()))]


async def load() -> list[Launcher]:
    try:
        stored = await console_secrets.read(SECRET)
        return unseal(stored[0]) if stored else []
    except (InvalidToken, ValueError, TypeError, duet_wake.WakeKeyMissing, SQLAlchemyError, OSError) as exc:
        log.error("cloud launchers: saved records unavailable (%s)", type(exc).__name__)
        return []


def session_link(kind: str, session: str) -> str:
    return KINDS[kind].link.format(session=session)


def _session(kind: Kind, response: httpx.Response) -> str | None:
    try:
        found = response.json().get(kind.session_field)
    except (ValueError, AttributeError):
        return None
    return found if isinstance(found, str) and kind.session.fullmatch(found) else None


async def fire(launcher: Launcher, text: str) -> Reply:
    """Одна попытка: повтор без ключа идемпотентности создал бы вторую сессию."""
    kind = KINDS[launcher.kind]
    header, before = kind.key_header
    async with httpx.AsyncClient(timeout=kind.timeout) as http:
        response = await http.post(
            kind.url.format(address=launcher.address), json={kind.text_field: text},
            headers={**kind.headers, header: before + launcher.token})
    return Reply(response.status_code, _session(kind, response) if response.is_success else None)
