"""Техническое сообщение серверного монитора: в комнату координатору, а не владельцу.

Запуск из scripts/vera3-monitor-notify.sh:
    docker exec vera3-bot-telegram python -m vera_shared.office.monitor_notice <message_id> <текст>
Код выхода 1 — сообщения в комнате нет, монитор повторит на следующем запуске."""
from __future__ import annotations

import asyncio
import logging
import sys

from sqlalchemy.exc import IntegrityError

from vera_shared.db.engine import get_session
from vera_shared.office.executors.broker_alerts import ALERT_TO
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.room.messages import add_message, already_posted

SENDER = "vera"
log = logging.getLogger(__name__)


async def post_monitor_notice(message_id: str, body: str) -> bool:
    """Повтор того же message_id второго сообщения не создаёт.

    Тревога машины — не поручение: в её тексте бывают «Проверьте…» и чужой вывод,
    поэтому пишем через add_message, минуя проверку поручений в post_message."""
    try:
        if not await already_posted(ACCESS_ROOM, message_id):
            async with get_session() as s:
                await add_message(s, room=ACCESS_ROOM, message_id=message_id,
                                  from_agent=SENDER, to_agent=ALERT_TO, body=body)
    except IntegrityError:
        return await already_posted(ACCESS_ROOM, message_id)
    except Exception as exc:
        log.warning("monitor notice %s not posted: %s", message_id, type(exc).__name__)
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    message_id, body = sys.argv[1:] if argv is None else argv
    return 0 if asyncio.run(post_monitor_notice(message_id, body)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
