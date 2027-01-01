"""Реестр апстримов: настройки из БД (с коротким кэшем), клиенты, лимиты.

Каждый вызов ограничен двумя рубежами: семафор на апстрим (не больше
`max_concurrency` параллельных вызовов, ожидание очереди — BUSY_WAIT_S) и
таймаут `timeout_s`. Зависший апстрим отвечает агенту ошибкой, а не держит хаб.
Секрет расшифровывается только при сборке клиента и живёт в его заголовках.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import InvalidToken
from vera_shared import flags
from vera_shared.db.models_hub import HubUpstreamRow
from vera_shared.hub.google_connectors import google_access
from vera_shared.hub.names import HubNameError
from vera_shared.hub.repo_oauth import open_grant
from vera_shared.hub.repo_upstreams import list_upstreams
from vera_shared.hub.secrets import HubKeyMissing, unseal
from vera_shared.hub.spec import needs_secret
from vera_shared.instagram import COMMAND as INSTAGRAM_COMMAND

from vera_hub.caller import AGENT_HEADER
from vera_hub.errors import UpstreamError
from vera_hub.server_mcp import COMMAND as SERVER_COMMAND
from vera_hub.server_mcp import ServerConnector
from vera_hub.upstream_http import HttpUpstream
from vera_hub.upstream_stdio import StdioUpstream
from vera_hub.upstream_token import OAuthToken

log = logging.getLogger(__name__)

CONFIG_TTL_S = 15.0
BUSY_WAIT_S = 2.0


class Client(Protocol):
    async def request(self, method: str, params: dict[str, Any],
                      extra: dict[str, str] | None = None) -> dict[str, Any]: ...

    async def close(self) -> None: ...


@dataclass(frozen=True)
class Upstream:
    id: int
    project: str
    slug: str
    transport: str
    url: str
    command: tuple[str, ...]
    auth_kind: str
    auth_header: str
    secret_enc: str | None = field(repr=False)
    enabled: bool
    timeout_s: int
    max_concurrency: int
    updated_at: datetime | None
    # Срок кеша ответов — не часть клиента: его правка не пересобирает соединение.
    cache_ttl_s: int = field(default=0, compare=False)
    # Грант OAuth меняется при каждом обновлении токена; это тот же коннектор, а не новая настройка.
    grant_enc: str | None = field(default=None, repr=False, compare=False)
    # Что о проверке уже записано в базе (health.py).
    health: str | None = field(default=None, compare=False)
    health_error: str | None = field(default=None, compare=False)
    health_at: datetime | None = field(default=None, compare=False)
    tool_count: int | None = field(default=None, compare=False)

    torrent_sources: tuple[str, ...] | None = None

    @classmethod
    def of(cls, row: HubUpstreamRow) -> Upstream:
        oauth = row.auth_kind == "oauth"
        return cls(row.id, row.project, row.slug, row.transport, row.url,
                   tuple(row.command or ()), row.auth_kind, row.auth_header,
                   None if oauth else row.secret_enc,
                   row.enabled, row.timeout_s, row.max_concurrency, row.updated_at,
                   int(getattr(row, "cache_ttl_s", None) or 0), row.secret_enc if oauth else None,
                   row.health, row.health_error, row.health_at, row.tool_count,
                   tuple(row.torrent_sources) if getattr(row, "torrent_sources", None) is not None else None)

    def blocker(self) -> str | None:
        """Почему апстрим не вызывается: disabled | needs_login | needs_secret | needs_config."""
        if not self.enabled:
            return "disabled"
        if self.auth_kind == "oauth":
            return None if self.grant_enc else "needs_login"
        if needs_secret(self.auth_kind) and not self.secret_enc:
            return "needs_secret"
        if self.transport == "stdio" and not self.command:
            return "needs_config"
        if self.transport == "http" and not self.url and self.auth_kind != "url":
            return "needs_config"
        return None

    def secret(self) -> str:
        """Открытый секрет, который уходит апстриму: ключ или текущий токен доступа."""
        if self.grant_enc:
            return open_grant(self.grant_enc)["access"]
        return unseal(self.secret_enc) if self.secret_enc else ""


def internal_hosts() -> frozenset[str]:
    raw = flags.text("HUB_INTERNAL_HOSTS")
    return frozenset(h.strip() for h in raw.split(",") if h.strip())


def _is_server(up: Upstream) -> bool:
    return (up.project, up.slug, up.transport, up.auth_kind, up.command) == (
        "vera", "server", "stdio", "none", SERVER_COMMAND)


def _build(up: Upstream, http: httpx.AsyncClient) -> Client:
    if (google := google_access(up.project, up.slug)) is not None:
        if up.transport != "http" or up.auth_kind not in ("bearer", "oauth"):
            raise UpstreamError("down", f"{google.title} needs HTTP with OAuth or a bearer token")
        from vera_hub.google_read import google_connector

        try:
            if up.auth_kind == "bearer":
                return google_connector(google, http, up.url, up.secret())
            grant = open_grant(up.grant_enc) if up.grant_enc else {}
            if not google.accepts_for(grant, up.url):
                raise UpstreamError("down", f"{google.title} needs a new read-only sign-in")
            return google_connector(google, http, up.url,
                                    token=OAuthToken(up.id, grant, http, expected_url=up.url))
        except HubNameError as error:
            raise UpstreamError("down", f"Invalid {google.title} property URL") from error
    if up.command == INSTAGRAM_COMMAND:
        if ((up.project, up.slug, up.transport, up.auth_kind) != ("vera", "instagram", "stdio", "none")
                or up.secret_enc or up.auth_header or up.url):
            raise UpstreamError("down", "Invalid Instagram connector configuration")
        from vera_hub.instagram_mcp import InstagramConnector

        return InstagramConnector()
    if ((up.project, up.slug, up.transport, up.auth_kind) == ("vera", "threads", "stdio", "none")
            and up.command == ("python", "-m", "vera_hub.threads_mcp")):
        from vera_hub.threads_mcp import ThreadsConnector

        return ThreadsConnector(http)
    if up.grant_enc:
        return HttpUpstream(http, up.url, {}, token=OAuthToken(up.id, open_grant(up.grant_enc), http, url=up.url))
    secret = up.secret()
    if up.transport == "stdio":
        env = {up.auth_header: secret} if up.auth_kind == "env" else {}
        return StdioUpstream(list(up.command), env)
    url, headers = up.url, {}
    if up.auth_kind == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif up.auth_kind == "header":
        headers[up.auth_header] = secret
    elif up.auth_kind == "url":
        url = secret
    if (up.project, up.slug) == ("vera", "torrent") and up.torrent_sources is not None:
        headers["X-Vera-Torrent-Sources"] = ",".join(up.torrent_sources) or "off"
    return HttpUpstream(http, url, headers, internal=urlsplit(url).hostname in internal_hosts())


class Registry:
    def __init__(self, loader: Callable[[], Awaitable[list[HubUpstreamRow]]] = list_upstreams,
                 http: httpx.AsyncClient | None = None) -> None:
        self._loader = loader
        self._http = http or httpx.AsyncClient(
            # Редиректы не идут: httpx снимает на чужом хосте только Authorization, а свой
            # заголовок с секретом и тело вызова ушли бы туда, куда укажет апстрим (и SSRF).
            # pool=3: пул, забитый зависшими апстримами, не держит вызовы к здоровым.
            timeout=httpx.Timeout(120.0, connect=5.0, pool=3.0), follow_redirects=False,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=16))
        self._cache: list[Upstream] = []
        # -inf, а не 0: monotonic() — это аптайм, и на свежем хосте он меньше TTL
        self._loaded_at = float("-inf")
        self._load_lock = asyncio.Lock()
        self._clients: dict[int, tuple[Upstream, Client]] = {}
        self._gates: dict[int, tuple[int, asyncio.Semaphore]] = {}
        self._busy: Counter[Client] = Counter()  # идущие вызовы
        self._retired: list[Client] = []  # заменённые и выключенные, ждут конца своих вызовов

    async def upstreams(self, fresh: bool = False) -> list[Upstream]:
        async with self._load_lock:
            if fresh or time.monotonic() - self._loaded_at > CONFIG_TTL_S:
                self._cache = [Upstream.of(r) for r in await self._loader()]
                self._loaded_at = time.monotonic()
                live = {u.id for u in self._cache if u.blocker() is None}
                for uid in [uid for uid in self._clients if uid not in live]:
                    self._retired.append(self._clients.pop(uid)[1])
                await self._close_retired()
            return list(self._cache)

    async def find(self, project: str, slug: str) -> Upstream | None:
        return next((u for u in await self.upstreams()
                     if u.project == project and u.slug == slug), None)

    async def _close_retired(self) -> None:
        # выбор и изъятие без await между ними: закрывать могут сразу несколько вызовов
        while (client := next((c for c in self._retired if not self._busy[c]), None)) is not None:
            self._retired.remove(client)
            try:
                await client.close()
            except Exception as exc:  # чужой клиент не должен ронять этот вызов
                log.warning("hub: closing a replaced client failed: %s", type(exc).__name__)

    def _client(self, up: Upstream) -> Client:
        # без await внутри: два вызова после правки настроек не строят два клиента
        # (лишний stdio-процесс остался бы без хозяина)
        cached = self._clients.get(up.id)
        if cached and cached[0] == up:
            return cached[1]
        if cached:
            self._retired.append(self._clients.pop(up.id)[1])
        try:
            client = ServerConnector(self._github) if _is_server(up) else _build(up, self._http)
        except (InvalidToken, HubKeyMissing, ValueError) as exc:
            raise UpstreamError("down", "upstream secret cannot be decrypted") from exc
        self._clients[up.id] = (up, client)
        return client

    @contextlib.asynccontextmanager
    async def _using(self, up: Upstream) -> AsyncIterator[Client]:
        """Клиент на время вызова: пока вызов идёт, его не закроют."""
        client = self._client(up)
        self._busy[client] += 1
        try:
            await self._close_retired()
            yield client
        finally:
            self._busy[client] -= 1
            if not self._busy[client]:
                del self._busy[client]
            await self._close_retired()

    def _gate(self, up: Upstream) -> asyncio.Semaphore:
        size, sem = self._gates.get(up.id, (0, None))
        if sem is None or size != up.max_concurrency:
            sem = asyncio.Semaphore(up.max_concurrency)
            self._gates[up.id] = (up.max_concurrency, sem)
        return sem

    async def call(self, up: Upstream, method: str, params: dict[str, Any],
                   agent: str = "", timeout_s: float | None = None, *,
                   studio_family: str | None = None,
                   authorize: Callable[[], Awaitable[bool]] | None = None) -> dict[str, Any]:
        if (reason := up.blocker()) is not None:
            raise UpstreamError("down", f"upstream {reason}")
        sem = self._gate(up)
        try:
            await asyncio.wait_for(sem.acquire(), BUSY_WAIT_S)
        except TimeoutError:
            raise UpstreamError("busy", "upstream is at its concurrency limit") from None
        try:
            async with self._using(up) as client:
                if authorize is not None and not await authorize():
                    raise PermissionError("Connector access revoked")
                extra = {AGENT_HEADER: agent} if agent else None
                if extra and studio_family:
                    extra["X-Vera-Studio-Family"] = studio_family
                return await asyncio.wait_for(client.request(method, params, extra),
                                              timeout_s or up.timeout_s)
        except TimeoutError:
            raise UpstreamError("timeout", f"upstream did not answer in {timeout_s or up.timeout_s}s") from None
        finally:
            sem.release()

    async def _github(self, tool: str, args: dict[str, Any], agent: str) -> dict[str, Any]:
        """Вызов соседнего коннектора `vera/github` для выкладки из `vera/server`."""
        up = await self.find("vera", "github")
        if up is None:
            raise UpstreamError("down", "vera/github is not connected")
        result = await self.call(up, "tools/call", {"name": tool, "arguments": args}, agent)
        body = result.get("structuredContent")
        if result.get("isError") or not isinstance(body, dict):
            raise ValueError("GitHub: " + str((result.get("content") or [{}])[0].get("text", "no answer"))[:500])
        return body

    async def close(self) -> None:
        for client in [*(c for _, c in self._clients.values()), *self._retired]:
            await client.close()
        self._clients.clear()
        self._retired.clear()
        await self._http.aclose()
