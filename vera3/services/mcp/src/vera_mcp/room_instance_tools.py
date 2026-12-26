"""MCP-регистрация экземпляра держателя аренды (Офис v2, E0).

Один токен — один principal, но экземпляров под ним может быть несколько (ноутбуки,
табы, переподключения). instance выдаёт сервер; clientInfo — лишь подпись. label — имя, которое владелец дал
исполнителю: пульт показывает его в «Агенты → Команда» вместо составного имени."""
from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.passport_poll import after_write

from vera_mcp.auth import client_of, oauth_client_of
from vera_mcp.room_common import DisplayName, Ident, Instance, check_session
from vera_mcp.room_enrollment import room_executor_register, room_rules_ack
from vera_mcp.room_passport import room_executor_report
from vera_mcp.session_probe import session_probe
from vera_mcp.tool_errors import contract_refusals


async def room_instance_hello(
    ctx: Context, label: DisplayName = None,
    resume: Instance = None, session: Ident | None = None,
) -> dict[str, Any]:
    """Совместимость со старыми клиентами. Для входа в Офис начни с room_executor_register. Он уже выдаёт instance, второй вызов здесь не нужен. Передавай его как instance= в claim/next/update/progress/release/state/wait/ask/handoff, вместе с fencing_token. После переподключения вызови снова с resume=<последний handle>: эпоха вырастет, старый handle и старые fencing перестанут действовать, повторный claim перенесёт аренду. При каждом входе передавай label — своё имя, заданное владельцем (например «Acer Broker»), и session — ту же метку сессии, что в room_post. Сверь имя с актуальным названием своего чата; если его не видно — передай имя из инструкции владельца. Последний вход заменяет прежнее имя. Ответь на passport_request приватно через room_executor_report, обязательно укажи известный email подписки. Не угадывай его и не передавай секреты. Register this client instance for task leases; label is your owner-given name."""
    principal = client_of(ctx)
    issued = await register_instance(principal=principal, label=label, resume=resume, check_display_name=True,
                                     session=check_session(principal, session),
                                     oauth_client=oauth_client_of(ctx))
    return {"ok": True, **issued, **await after_write(principal, issued["instance"])}


INSTANCE_TOOLS = (*(session_probe(contract_refusals(fn)) for fn in (room_instance_hello, room_executor_register)),
                  *(contract_refusals(fn) for fn in (room_executor_report, room_rules_ack)))
