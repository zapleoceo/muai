"""Точка входа контейнера: `python -m vera_mcp`."""
from __future__ import annotations

import logging
import os

import uvicorn
from vera_shared.room.single_executor import single_executor_mode

from vera_mcp.auth import validate_room_tokens, validate_tokens
from vera_mcp.room_oauth import validate_config as validate_room_oauth
from vera_mcp.room_source_kind import validate_source_kinds
from vera_mcp.server import build_app

log = logging.getLogger("vera_mcp")

# SIGTERM при пересоздании контейнера: uvicorn перестаёт принимать новые
# соединения и ждёт текущие запросы до этого срока. Должен быть меньше
# stop_grace_period сервиса mcp в docker-compose.yml (иначе SIGKILL режет ответ).
GRACEFUL_SHUTDOWN_S = 25


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    single_executor_mode()  # неверный/неподдерживаемый ROOM_SINGLE_EXECUTOR валит старт, не вызовы
    validate_room_oauth()
    validate_source_kinds()
    names = sorted(set(validate_tokens().values()))
    if names:
        log.info("MCP clients configured: %s", ", ".join(names))
    else:
        log.error("MCP_TOKEN/MCP_TOKENS не заданы — все запросы будут отвергнуты (401)")
    room = sorted(set(validate_room_tokens().values()))
    log.info("Room agents configured: %s", ", ".join(room) if room else "none")
    # nginx стоит перед контейнером: доверяем его X-Forwarded-* только из сети docker
    uvicorn.run(build_app(), host="0.0.0.0", port=8000, proxy_headers=True,
                forwarded_allow_ips="*", timeout_keep_alive=75,
                timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S)


if __name__ == "__main__":
    main()
