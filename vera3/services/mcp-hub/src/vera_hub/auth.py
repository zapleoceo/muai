"""Вход в хаб: свой токен у каждого агента, в БД только sha256.

Найденный по токену `vhub_…` агент кэшируется на AGENT_CACHE_S: отключение или
ротация в админке действует не позже чем через это время. OAuth-грант (Duet и DOT,
право `*`) в кэш не попадает: грант, включение и права агента читаются из БД на
каждом запросе, поэтому отзыв гранта, отключение агента и снятие права действуют со
следующего вызова, в том числе на уже открытом соединении (хаб stateless, без
долгих потоков). Неверный токен тоже кэшируется — перебор не превращается в
нагрузку на БД.
"""
from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from vera_shared.db.models_hub import HubAgentRow
from vera_shared.hub.oauth import agent_by_grant
from vera_shared.hub.repo_agents import agent_by_token, touch_agent
from vera_shared.hub.secrets import AGENT_TOKEN_PREFIX, token_hash

AGENT_CACHE_S = 30.0
TOUCH_EVERY_S = 300.0
_MAX_TOKEN = 256
CACHE_LIMIT = 1024


@dataclass(frozen=True)
class AgentCtx:
    id: int
    name: str
    allow: tuple[str, ...]
    tools_mode: str = "full"
    access_generation: int | None = None


Lookup = Callable[[str], Awaitable[HubAgentRow | None]]


async def agent_for_bearer(token: str) -> HubAgentRow | None:
    """Токен хаба `vhub_…` или OAuth-грант Веры на ресурс `/hub/mcp` (Duet, DOT)."""
    if token.startswith(AGENT_TOKEN_PREFIX):
        return await agent_by_token(token)
    return await agent_by_grant(token)


def cacheable(token: str) -> bool:
    """Кэшировать найденного агента можно только по токену хаба: OAuth-грант
    проверяется на каждом запросе, чтобы отзыв действовал сразу."""
    return token.startswith(AGENT_TOKEN_PREFIX)


class AgentAuth:
    def __init__(self, lookup: Lookup = agent_for_bearer,
                 touch: Callable[[int], Awaitable[None]] = touch_agent) -> None:
        self._lookup, self._touch = lookup, touch
        self._cache: dict[str, tuple[float, AgentCtx | None]] = {}
        self._misses: dict[str, tuple[float, AgentCtx | None]] = {}
        self._touched: dict[int, float] = {}

    def _remember(self, key: str, now: float, agent: AgentCtx | None) -> None:
        # Неверные токены живут отдельно: поток мусорных токенов вытесняет только
        # друг друга, а не кэш настоящих агентов.
        cache = self._cache if agent else self._misses
        while len(cache) >= CACHE_LIMIT:
            cache.pop(next(iter(cache)))
        cache[key] = (now, agent)

    async def resolve(self, authorization: str | None) -> AgentCtx | None:
        scheme, _, token = (authorization or "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token or len(token) > _MAX_TOKEN:
            return None
        key = token_hash(token)
        now = time.monotonic()
        hit = self._cache.get(key) or self._misses.get(key)
        if hit and now - hit[0] < AGENT_CACHE_S:
            agent = hit[1]
        else:
            row = await self._lookup(token)
            agent = AgentCtx(row.id, row.name, tuple(row.allow or ()),
                             getattr(row, "tools_mode", None) or "full", getattr(row, "access_generation", None)) if row else None
            if agent is None or cacheable(token):
                self._remember(key, now, agent)
        last = self._touched.get(agent.id) if agent else None
        if agent and (last is None or now - last > TOUCH_EVERY_S):
            self._touched[agent.id] = now
            await self._touch(agent.id)
        return agent
