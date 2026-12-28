"""The one place where an exception of a tool becomes the answer of the client, for every MCP server here.

mcp 2.x shows only the text of ToolError. Our own refusals say what is wrong, so they go out with a code.
Anything else may carry SQL, tokens or data from a dependency: the client gets a number, the log gets the rest."""
from __future__ import annotations

import dis
import functools
import inspect
import logging
import uuid
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError
from vera_shared.redact_view import redact_view

from vera_mcp.tool_errors import known_refusal

log = logging.getLogger(__name__)
#: Packages whose `raise` statements are written for the caller. Configuration and transport code is not among them.
OURS = ("vera_mcp", "vera_shared.room", "vera_shared.memory", "vera_shared.graph", "vera_shared.links",
        "vera_shared.knowledge", "vera_shared.journal")
CODES: tuple[tuple[type[Exception], str], ...] = (
    (PermissionError, "not_allowed"), (LookupError, "not_found"), (ValueError, "invalid_request"),
    (RuntimeError, "refused"))
TEXT_CHARS = 500
_RAISE = dis.opmap["RAISE_VARARGS"]


def raised_by_us(exc: BaseException) -> bool:
    """An explicit `raise` in our code. `int('x')` or a missing key on our line is a defect, not a refusal."""
    tb = exc.__traceback__
    if tb is None:
        return False
    while tb.tb_next is not None:
        tb = tb.tb_next
    module = str(tb.tb_frame.f_globals.get("__name__", ""))
    ours = any(module == name or module.startswith(f"{name}.") for name in OURS)
    return ours and tb.tb_frame.f_code.co_code[tb.tb_lasti] == _RAISE


def answer_for(exc: Exception, tool: str, *, undone: bool = False) -> str:
    """undone: the caller knows that nothing was written."""
    if text := known_refusal(exc):
        return text
    code = next((code for kind, code in CODES if isinstance(exc, kind)), None)
    detail = str(exc.args[0]) if exc.args else ""
    if code and detail and raised_by_us(exc):
        if exc.__cause__ is not None:
            log.warning("tool %s refused: %s", tool, code, exc_info=exc)
        return redact_view(f"{code}: {detail}")[:TEXT_CHARS]
    number = uuid.uuid4().hex[:12]
    log.error("tool %s failed, error %s", tool, number, exc_info=exc)
    check = "" if undone else "Запись могла пройти: проверь результат перед повтором. "
    return (f"internal_error: внутренняя ошибка сервера, номер {number}. {check}"
            "Если повторится, передай номер разработчику.")


def guarded(tool: Callable[..., Any], *, private: bool = False) -> Callable[..., Any]:
    name = getattr(tool, "__name__", "tool")

    @functools.wraps(tool)
    async def checked(*args: Any, **kwargs: Any) -> Any:
        try:
            result = tool(*args, **kwargs)
            return await result if inspect.isawaitable(result) else result
        except (ToolError, ResourceError, MCPError):
            raise
        except Exception as exc:
            if private:
                # A decoder or transport exception can contain the attachment.
                # Do not pass its message or traceback to the SDK or to the log.
                log.error("tool %s failed (%s)", name, type(exc).__name__)
                raise ToolError("Telegram operation failed. Check status and history before retrying.") from None
            raise ToolError(answer_for(exc, name)) from exc
    return checked


class GuardedServer(MCPServer):
    """Every registration ends here, so a new tool cannot miss the conversion."""

    private_arguments = False

    def add_tool(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().add_tool(guarded(fn, private=self.private_arguments), *args, **kwargs)


class TelegramHubServer(GuardedServer):
    """The SDK validates before calling guarded() and otherwise echoes rejected input."""

    private_arguments = True

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            if isinstance(exc.__cause__, ValidationError):
                raise ToolError("invalid_arguments: check the Telegram tool schema") from None
            raise
