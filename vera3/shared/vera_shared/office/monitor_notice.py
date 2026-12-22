"""Техническое сообщение серверного монитора: в комнату координатору, а не владельцу.

Запуск из scripts/vera3-monitor.sh:
    docker exec vera3-bot-telegram python -m vera_shared.office.monitor_notice <message_id> <текст>
Код выхода 1 — сообщения в комнате нет, монитор повторит на следующем запуске."""
from __future__ import annotations

import asyncio
import sys

from vera_shared.office.executors.broker_alerts import post_alert

SENDER = "vera"


async def post_monitor_notice(message_id: str, body: str) -> bool:
    """Повтор того же message_id второго сообщения не создаёт."""
    return await post_alert(message_id, SENDER, body)


def main(argv: list[str] | None = None) -> int:
    message_id, body = sys.argv[1:] if argv is None else argv
    return 0 if asyncio.run(post_monitor_notice(message_id, body)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
