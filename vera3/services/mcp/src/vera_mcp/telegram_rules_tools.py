"""Owner's reaction rules for new incoming Telegram messages, edited through Claude Duet."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from vera_shared import telegram_duet as duet
from vera_shared.db import react_rules
from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.db.models_react import DEFAULT_TZ
from vera_shared.text_limits import MAX_TEXT_CHARS

from vera_mcp.auth import REALM_SCOPE_KEY, client_of
from vera_mcp.telegram_tools import DUET_SCOPES_KEY

AUDIT_KIND = "telegram_react"
Ids = Annotated[list[Annotated[int, Field(ge=-(2**63), le=2**63 - 1)]], Field(max_length=200)]
Words = Annotated[list[Annotated[str, Field(min_length=1, max_length=64)]], Field(max_length=50)]
Hour = Annotated[int, Field(ge=0, le=23)]


def _require_rules(ctx: Context) -> None:
    scope = ctx.request_context.request.scope
    if (scope.get(REALM_SCOPE_KEY) != duet.TELEGRAM or client_of(ctx) != duet.ACTOR
            or duet.RULES not in scope.get(DUET_SCOPES_KEY, ())):
        raise ToolError("Managing reaction rules is not granted (telegram:rules)")


async def _audit(tool: str, rule_id: int | None) -> None:
    """Who changed which rule and when; never the rule's words or instructions."""
    async with get_session() as db:
        db.add(McpAuditRow(client=duet.ACTOR, tool=tool, target_kind=AUDIT_KIND,
                           target_id=rule_id, args={}, status="done"))


async def telegram_rules_list(ctx: Context) -> dict[str, Any]:
    """List Vera's reaction rules for new incoming Telegram messages, first match wins by priority."""
    _require_rules(ctx)
    return {"rules": [r.view() for r in await react_rules.list_rules()]}


async def telegram_rule_set(
        ctx: Context, name: Annotated[str, Field(min_length=1, max_length=80)],
        action: Literal["none", "notify", "digest", "draft"], rule_id: int | None = None,
        enabled: bool = True, priority: Annotated[int, Field(ge=0, le=10_000)] = 100,
        chat_ids: Ids | None = None, sender_ids: Ids | None = None,
        chat_kinds: list[Literal["private", "group", "channel"]] | None = None,
        keywords: Words | None = None, weekdays: list[Annotated[int, Field(ge=0, le=6)]] | None = None,
        hour_from: Hour | None = None, hour_to: Hour | None = None, tz: str = DEFAULT_TZ,
        digest_minutes: Annotated[int, Field(ge=15, le=10_080)] | None = None,
        instructions: Annotated[str, Field(max_length=MAX_TEXT_CHARS)] | None = None,
        allow_llm: bool = False) -> dict[str, Any]:
    """Create (no rule_id) or replace a rule. Empty filters match everything. Actions: none (stay silent), notify (message to the owner in Vera's bot), digest (summary every digest_minutes), draft (a reply draft in the bot with Send / Edit / Skip; it uses a model only if allow_llm and the server allows it). Nothing is ever sent to a chat without the owner's button. Hours are local to tz; hour_from > hour_to wraps midnight."""
    _require_rules(ctx)
    try:
        rule = await react_rules.set_rule(
            rule_id, name=name, action=action, enabled=enabled, priority=priority,
            chat_ids=chat_ids, sender_ids=sender_ids, chat_kinds=chat_kinds, keywords=keywords,
            weekdays=weekdays, hour_from=hour_from, hour_to=hour_to, tz=tz,
            digest_minutes=digest_minutes, instructions=instructions, allow_llm=allow_llm)
    except (react_rules.RuleInvalid, LookupError) as exc:
        raise ToolError(str(exc)) from None
    await _audit("rule_set", rule.id)
    return {"rule": rule.view()}


async def telegram_rule_delete(ctx: Context, rule_id: int) -> dict[str, Any]:
    """Delete one reaction rule by id."""
    _require_rules(ctx)
    deleted = await react_rules.delete_rule(rule_id)
    if deleted:
        await _audit("rule_delete", rule_id)
    return {"deleted": deleted, "rule_id": rule_id}


def register_rules_tools(server: Any) -> None:
    server.tool(annotations=ToolAnnotations(readOnlyHint=True))(telegram_rules_list)
    for tool in (telegram_rule_set, telegram_rule_delete):
        server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                                idempotentHint=True, openWorldHint=False))(tool)
