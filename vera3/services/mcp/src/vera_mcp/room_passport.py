"""Self-report available to authenticated Room agents independently of dispatch permissions."""
from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.agent_names import UNKNOWN, stated_model
from vera_shared.office.registry import passport
from vera_shared.room.lease_instances import SEPARATOR, instance_profile
from vera_shared.room.passport_poll import is_executor
from vera_shared.room.task_status import FINAL_STATUSES
from vera_shared.timeutil import utc_naive_now

from vera_mcp import office_rules
from vera_mcp.auth import client_of
from vera_mcp.office_passport_types import (
    AccountClaim,
    Hardware,
    LimitsSource,
    LimitWindow,
    ModelClaim,
    WorkItem,
    limits_of,
    profile_of,
)
from vera_mcp.room_enrollment import Handle, briefing


async def _work_check(principal: str, result: dict[str, Any], work: list[WorkItem] | None) -> dict[str, Any]:
    """Compare with the authenticated passport receipt. Never look up a reported task by ID."""
    async with get_session() as db:
        held = set(await db.scalars(select(RoomTaskRow.task_id).where(
            RoomTaskRow.room == "main", RoomTaskRow.lease_holder == principal,
            RoomTaskRow.holder_instance == result["executor_id"], RoomTaskRow.holder_epoch == result["epoch"],
            RoomTaskRow.lease_until > utc_naive_now(), RoomTaskRow.status.not_in(FINAL_STATUSES),
        )))
    declared = {item.task_id for item in work or ()}
    return {
        "room": "main", "missing_from_report": sorted(held - declared),
        "without_current_lease": sorted(declared - held),
        "advice": ("Сверь work с арендой этой сессии в main. Добавь пропущенные задачи в отчёт. "
                   "По задачам без действующей аренды сначала проверь право продолжить."
                   if declared != held else "Отчёт совпадает с действующими арендами в main."),
    }


async def _named_model(instance: str, epoch: int) -> ModelClaim | None:
    """The exact model that this registration has already named in its passport."""
    async with get_session() as db:
        reg = await db.get(OfficeExecutorRow, instance.partition(SEPARATOR)[0])
    named = (reg.model or {}) if reg and reg.epoch == epoch else {}
    return ModelClaim(**named) if stated_model(named.get("declared")) not in (None, UNKNOWN) else None


async def room_executor_report(
    ctx: Context, instance: Handle,
    model: ModelClaim | None = None, hardware: Hardware | None = None,
    limits: Annotated[list[LimitWindow], Field(max_length=16)] | None = None,
    limits_source: LimitsSource = "unknown",
    plan: Annotated[str, Field(max_length=64)] | None = None,
    provider_account: AccountClaim | None = None,
    work: Annotated[list[WorkItem], Field(max_length=32)] | None = None,
    runtime_settings: passport.RuntimeSettings | None = None,
) -> dict[str, Any]:
    """Приватный самоотчёт своего экземпляра. Укажи модель, hardware.name (Acer, Asus или другое), окна limits с percent_used, resets_at и measured_at (в приложении Claude — инструмент get_usage). Нет данных — limits=null и limits_source=unknown. При входе и каждые 30 минут проверь паспорт. Самостоятельно определи email подписки текущей сессии через штатный профиль клиента (в Codex — account/read, в Claude Code — переменная окружения CLAUDE_CODE_USER_EMAIL). Не спрашивай владельца и не читай файлы авторизации. Если известен, обязательно укажи приватно в provider_account.label, провайдера в provider_account.provider. Если адрес неизвестен, передай provider_account=null. Не угадывай, не подставляй Office principal и не передавай секреты. 7d и week — одно окно week. В runtime_settings передавай в каждом отчёте client (codex-desktop, codex-cli, claude-code, claude-desktop, other) и состояния prompt, tools, connectors: local (меняются в самом клиенте), unavailable или unknown. Содержимое настроек не передавай. Не публикуй эти данные в комнате. Не даёт доступа или готовности."""
    principal = client_of(ctx)
    if not is_executor(principal):
        raise ValueError("executor token required")
    if limits and any(w.percent_used is not None and not 0 <= w.percent_used <= 100 for w in limits):
        raise ValueError("percent_used must be in [0,100]")
    info = await instance_profile(principal, instance)
    if not model and info.get("executor_model"):
        entered = info["executor_model"]
        model = (await _named_model(instance, info["epoch"]) if entered == UNKNOWN else None
                 ) or ModelClaim(declared=entered)
    report = passport.UsageReport(
        profile_of(model, plan, provider_account, hardware), limits_of(limits),
        limits_source if limits else "unknown", [w.model_dump() for w in work or ()],
        runtime_settings=runtime_settings)
    result = {"ok": True, **await passport.office_report(principal, instance, report, room_only=True)}
    if not info.get("executor_model"):
        return result
    if (info.get("rules_epoch") != info["epoch"] or info.get("rules_version") != office_rules.VERSION
            or info.get("rules_digest") != office_rules.DIGEST):
        return {**result, "next_step": "room_rules_ack"}
    visit = briefing(info)
    visit["pm_briefing"]["work_check"] = await _work_check(principal, result, work)
    return {**result, **visit}
