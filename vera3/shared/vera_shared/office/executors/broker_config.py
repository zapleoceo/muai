"""OFFICE_BROKER_EXECUTORS — какие воркеры брокера становятся исполнителями Офиса.

Формат: `broker-claude=claude@<account>,broker-codex=codex@<account>[/<max_parallel>]`.
Принципал обязан начинаться с `broker-`: так он не совпадает ни с одним человеческим или
клиентским принципалом (`claude`, `codex`), и у него свои tier, допуски и отзыв. Пусто —
ни одного исполнителя: ничего не регистрируется. Флаг читается на каждом такте, поэтому
удаление записи отзывает исполнителя без рестарта."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Literal

ENV = "OFFICE_BROKER_EXECUTORS"
MAX_PARALLEL_CAP = 4
_ENTRY_RE = re.compile(r"^(broker-[a-z0-9_-]{1,57})=(claude|codex)@"
                       r"([A-Za-z0-9][A-Za-z0-9_.:-]{0,63})(?:/([1-9]))?$")

BrokerCapability = Literal["agent:claude", "agent:codex"]


@dataclass(frozen=True)
class BrokerWorker:
    principal: str
    capability: BrokerCapability
    account_id: str
    max_parallel: int = 1

    @property
    def runtime(self) -> str:
        return f"aibroker-{self.capability.removeprefix('agent:')}"


def parse_workers(raw: str | None) -> tuple[BrokerWorker, ...]:
    workers: dict[str, BrokerWorker] = {}
    for entry in (raw or "").split(","):
        if not entry.strip():
            continue
        m = _ENTRY_RE.match(entry.strip())
        if m is None:
            raise ValueError(f"{ENV} entries look like broker-claude=claude@<account>[/n], "
                             f"got {entry.strip()!r}")
        principal, kind, account, parallel = m.groups()
        if principal in workers:
            raise ValueError(f"{ENV} lists {principal} twice")
        capability: BrokerCapability = "agent:claude" if kind == "claude" else "agent:codex"
        workers[principal] = BrokerWorker(principal, capability, account,
                                          min(int(parallel or 1), MAX_PARALLEL_CAP))
    return tuple(workers.values())


def configured_workers() -> tuple[BrokerWorker, ...]:
    return parse_workers(os.environ.get(ENV))
