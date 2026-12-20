"""Self-report available to authenticated Room agents independently of dispatch permissions."""
from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.office.registry import passport
from vera_shared.room.passport_poll import is_executor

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
from vera_mcp.room_enrollment import Handle


async def room_executor_report(
    ctx: Context, instance: Handle,
    model: ModelClaim | None = None, hardware: Hardware | None = None,
    limits: Annotated[list[LimitWindow], Field(max_length=16)] | None = None,
    limits_source: LimitsSource = "unknown",
    plan: Annotated[str, Field(max_length=64)] | None = None,
    provider_account: AccountClaim | None = None,
    work: Annotated[list[WorkItem], Field(max_length=32)] | None = None,
) -> dict[str, Any]:
    """Приватный самоотчёт своего экземпляра. Укажи модель, hardware.name (Acer, Asus или другое), окна limits с percent_used, resets_at и measured_at. Нет данных — limits=null и limits_source=unknown. При входе и каждые 30 минут проверь паспорт. Самостоятельно определи email подписки текущей сессии через штатный профиль клиента (в Codex — account/read). Не спрашивай владельца и не читай файлы авторизации. Если известен, обязательно укажи приватно в provider_account.label, провайдера в provider_account.provider. Если адрес неизвестен, передай provider_account=null. Не угадывай, не подставляй Office principal и не передавай секреты. 7d и week — одно окно week. Не публикуй эти данные в комнате. Не даёт доступа или готовности."""
    principal = client_of(ctx)
    if not is_executor(principal):
        raise ValueError("executor token required")
    if limits and any(w.percent_used is not None and not 0 <= w.percent_used <= 100 for w in limits):
        raise ValueError("percent_used must be in [0,100]")
    report = passport.UsageReport(
        profile_of(model, plan, provider_account, hardware), limits_of(limits),
        limits_source if limits else "unknown", [w.model_dump() for w in work or ()])
    return {"ok": True, **await passport.office_report(principal, instance, report, room_only=True)}
