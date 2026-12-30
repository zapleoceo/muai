"""Агент за MCP-хабом — тот же агент: имя клиента `<агент>` вместо общего `hub`.

Хаб ходит в /mcp одним сервисным токеном (запись `hub` в ROOM_TOKENS и
MCP_TOKENS) и передаёт имя своего агента заголовком X-Vera-Hub-Agent. Агента хаб
уже проверил его собственным токеном, а сам хаб проверен сервисным токеном, поэтому
X через хаб и X напрямую — одна личность: одни сообщения, карточки и аренды.
Заголовок учитывается ТОЛЬКО у клиентов из HUB_DELEGATE_CLIENTS: у любого
другого токена он ничего не меняет, так что снаружи имя не подделать. Имена
сервисных клиентов хаба и служебных авторов Офиса (`_SYSTEM`: владелец, Вера,
ОТК, сторож и другие) заголовком не выдаются: такой вызов остаётся `hub`. Права на коннекторы хаба
решают `/mcp/telegram-hub` и `/mcp/google-hub` по базе хаба, не это имя.
Прежние записи комнаты `hub/X` переименованы в X миграцией 145.
"""
from __future__ import annotations

import re

from vera_shared import flags

HUB_AGENT_HEADER = b"x-vera-hub-agent"
_AGENT = re.compile(r"[a-z][a-z0-9_-]{1,31}")
# Authors that are not agents: the owner, Vera and Office services. Their names carry checks elsewhere
# (owner_block, full_brief.WRITER, OFFICE_OWNER_VOICE_PRINCIPALS) or sign old records (office-qa),
# so the hub cannot hand them to one of its agents.
_SYSTEM = frozenset({"owner", "dima", "vera", "office-qa", "office_dashboard", "office-dashboard", "office_pm", "sim",
                     "watchdog", "intake", "memory-judge", "knowledge-facts", "veranda_bot",
                     "unknown"})


def hub_clients() -> frozenset[str]:
    raw = flags.text("HUB_DELEGATE_CLIENTS")
    return frozenset(n.strip() for n in raw.split(",") if n.strip())


def delegated_client(client: str, headers: list[tuple[bytes, bytes]]) -> str:
    services = hub_clients()
    if client not in services:
        return client
    agent = next((v.decode("latin-1") for k, v in headers if k.lower() == HUB_AGENT_HEADER), "")
    if not _AGENT.fullmatch(agent) or agent in services or agent in _SYSTEM:
        return client
    return agent
