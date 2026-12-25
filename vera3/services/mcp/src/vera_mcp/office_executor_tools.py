"""MCP-инструменты исполнителя Офиса v2: hello, wait, проба, состояние, accept/decline (E4).

Включаются поимённо: OFFICE_EXECUTOR_TOOLS=claude[,codex] — список принципалов, которым
можно звать инструменты (канарейка по одному токену); пусто — инструментов нет. Принципал
— из токена, экземпляр — handle из room_instance_hello. ready ставит только засчитанная
проба; доступ к проекту проба не подтверждает. Оферы приходят только по проектам
OFFICE_DISPATCH_CANARY, задачу выдаёт только CAS office_accept."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared import flags
from vera_shared.office.access_library import access_guide
from vera_shared.office.dispatch import accept, offer_batches
from vera_shared.office.registry import enrollment, passport, probing
from vera_shared.room.lease_instances import instance_profile
from vera_shared.room.passport_poll import after_write

from vera_mcp import office_probe_binding, office_rules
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
from vera_mcp.room_common import Batch, DisplayName, Ident, Project, check_session
from vera_mcp.room_enrollment import registration_gate, reported, rules_reminder
from vera_mcp.room_redact import tasks_view
from vera_mcp.tool_errors import ToolsDisabled, contract_refusals

Handle = Annotated[str, Field(min_length=1, max_length=200)]
Short = Annotated[str, Field(min_length=1, max_length=64)]
Plan = Annotated[str, Field(max_length=64)]
ENV = "OFFICE_EXECUTOR_TOOLS"


def allowed_principals() -> frozenset[str]:
    return frozenset(p.strip() for p in flags.text(ENV).split(",") if p.strip())


def enabled() -> bool:
    return bool(allowed_principals())


def _principal(ctx: Context) -> str:
    principal = client_of(ctx)
    if principal not in allowed_principals():
        raise ToolsDisabled(f"office executor tools are not enabled for {principal}")
    return principal


async def office_hello(
    ctx: Context, instance: Handle, runtime: Short,
    machine: Annotated[str, Field(min_length=1, max_length=128)],
    account: Short | None = None,
    projects_available: Annotated[list[Project], Field(max_length=32)] | None = None,
    max_parallel: Annotated[int, Field(ge=1, le=16)] = 1,
    registration_version: Literal[1, 2, 3] = 1,
    model: ModelClaim | None = None, plan: Plan | None = None,
    provider_account: AccountClaim | None = None, hardware: Hardware | None = None,
    name: DisplayName = None, session: Ident | None = None,
) -> dict[str, Any]:
    """Только клиент исполнителя v2 с готовым instance. Для входа в Офис используй room_executor_register. При каждом входе передавай name — своё имя, заданное владельцем (например «Acer Broker»), и session — метку сессии из room_post: пульт показывает это имя в «Агенты → Команда». Сверь имя с актуальным названием своего чата; если его не видно — передай имя из инструкции владельца. Последний вход заменяет прежнее имя. Клиенты передают registration_version=3 (или 2) и account, совпадающий с именем подключения Офиса. В v3 добавь паспорт: model{declared,effort}, plan, provider_account{provider,label=email аккаунта}, hardware{name,os,cpu,ram_gb,gpu,npu}. Самостоятельно определи email подписки текущей сессии через штатный профиль клиента (в Codex — account/read, в Claude Code — переменная окружения CLAUDE_CODE_USER_EMAIL). Не спрашивай владельца и не читай файлы авторизации. Если известен, обязательно укажи приватно в provider_account.label, провайдера в provider_account.provider. Если адрес неизвестен, передай provider_account=null. Не угадывай, не подставляй Office principal и не передавай секреты. 7d и week — одно окно week. Без model v3 ответ содержит passport_complete=false, дополни паспорт через office_report. Работу это не останавливает. Версия 1 сохранена для старых клиентов. Готовность даёт проба, доступ к проекту проверяется отдельно. Затем зови office_report при каждом заходе и не реже раза в 30 минут. Register as an Office executor."""
    profile = (profile_of(model, plan, provider_account, hardware)
               if registration_version >= 3 else None)
    principal = client_of(ctx)
    if principal not in allowed_principals():
        scope = await office_probe_binding.checked(principal, instance, hello=True)
        if (machine != scope.machine or projects_available != [scope.project] or account != principal
                or registration_version < 2 or max_parallel != 1 or name or session not in (None, scope.session)):
            raise ToolsDisabled
    claim = enrollment.HelloClaim(runtime, machine, account, tuple(projects_available or ()),
                                  max_parallel, registration_version, profile,
                                  name=name or None, session=check_session(principal, session))
    result = await enrollment.office_hello(principal, instance, claim)
    if (registration_version == 3 and principal in allowed_principals()
            and not reported(await instance_profile(principal, instance))):
        result["next_step"] = "office_report"
    return {"ok": True, **result, "rules": office_rules.snapshot(), **await after_write(principal, instance)}


async def office_wait(ctx: Context, instance: Handle) -> dict[str, Any]:
    """Только ожидание оферов v2 после office_hello. В Room после room_executor_register и подтверждения правил используй room_inbox_wait. Опрос v2: продлевает живую готовность и выдаёт пробу (probe_id, challenge), если нужна. Ответь на неё office_probe_result. Poll for probes."""
    principal = _principal(ctx)
    return {"ok": True, **await probing.office_wait(principal, instance), **await after_write(principal, instance)}


async def office_probe_result(
    ctx: Context, instance: Handle, probe_id: Short,
    answer: Annotated[str, Field(min_length=1, max_length=200)],
) -> dict[str, Any]:
    """Ответ на пробу из office_wait: верни challenge как есть. Повтор того же ответа безопасен: вернёт исход той пробы, а текущую готовность — в current_status/current_ready_until. Answer a readiness probe."""
    reply = await probing.office_probe_result(_principal(ctx), instance, probe_id, answer)
    verdict, current = reply.verdict, reply.current_ready_until
    return {"ok": True, "status": verdict.status, "passed": verdict.passed,
            "ready_until": verdict.ready_until.isoformat() if verdict.ready_until else None,
            "current_status": reply.current_status,
            "current_ready_until": current.isoformat() if current else None}


async def office_state(
    ctx: Context, instance: Handle,
    status: Literal["busy", "sleeping", "quota", "offline"],
    quota_state: Literal["ok", "low", "exhausted"] | None = None,
    quota_reset_at: datetime | None = None,
) -> dict[str, Any]:
    """Сообщить о себе: занят, сплю, квота, offline. ready выставить нельзя. Report own state."""
    status_now = await enrollment.office_state(_principal(ctx), instance, status, quota_state,
                                               quota_reset_at)
    return {"ok": True, "status": status_now}


async def office_report(
    ctx: Context, instance: Handle,
    limits: Annotated[list[LimitWindow], Field(max_length=16)] | None = None,
    limits_source: LimitsSource = "unknown",
    work: Annotated[list[WorkItem], Field(max_length=32)] | None = None,
    model: ModelClaim | None = None, plan: Plan | None = None,
    provider_account: AccountClaim | None = None, hardware: Hardware | None = None,
) -> dict[str, Any]:
    """Самоотчёт сессии при каждом заходе и не реже раза в 30 минут. limits — окна из Claude Code get_usage: plan.windows[] как {window: label, percent_used: percentUsed, resets_at: resetsAt, measured_at: сейчас}, limits_source=get_usage; нет данных — limits=null, limits_source=unknown. work — задачи и число субагентов. Самостоятельно определи email подписки текущей сессии через штатный профиль клиента (в Codex — account/read, в Claude Code — переменная окружения CLAUDE_CODE_USER_EMAIL). Не спрашивай владельца и не читай файлы авторизации. Если известен, обязательно укажи приватно в provider_account.label, провайдера в provider_account.provider. Если адрес неизвестен, передай provider_account=null. Не угадывай, не подставляй Office principal и не передавай секреты. 7d и week — одно окно week. Пульт группирует сессии по аккаунту. Report usage limits and work."""
    report = passport.UsageReport(profile_of(model, plan, provider_account, hardware),
                                  limits_of(limits), limits_source,
                                  [w.model_dump() for w in work or ()])
    return {"ok": True, **await passport.office_report(_principal(ctx), instance, report)}


async def office_accept(
    ctx: Context, instance: Handle, offer_id: Short,
    offer_epoch: Annotated[int, Field(ge=1)], batch: Batch = None,
) -> dict[str, Any]:
    """Принять офер из office_wait (CAS): при успехе — аренда задачи и fencing_token для room_task_progress/release. Название и проект задачи — только здесь: офер из office_wait непрозрачен. Повтор того же accept после потери ответа вернёт тот же fencing. Если в офере есть batch_offer, вместе с задачей закрепляются смежные: номера захвата и порядок в batch.cards, тексты в batch.tasks. batch=<число> берёт меньше, batch=1 только саму задачу офера. offer_lost — офер уже не твой; not_allowed — сейчас тебе нельзя. Accept an offer."""
    if required := await registration_gate(_principal(ctx), instance):
        return required
    got = await accept.office_accept(_principal(ctx), instance, offer_id, offer_epoch, batch=batch)
    given = await offer_batches.accepted_batch(offer_id, got)
    return {"ok": True, "task_id": got.task_id, "fencing_token": got.fencing_token,
            "instance_id": got.instance_id, "epoch": got.epoch, "project": got.project,
            "title": got.title, "access_guide": access_guide(got.project),
            **({"batch": {**given, "tasks": tasks_view(given["tasks"])}} if given else {}), **rules_reminder()}


async def office_decline(
    ctx: Context, instance: Handle, offer_id: Short,
    offer_epoch: Annotated[int, Field(ge=1)],
    reason: Literal["busy", "quota", "no_repo", "no_access", "probe_failed", "other"],
) -> dict[str, Any]:
    """Отказаться от офера с причиной; следующий раунд уйдёт другому. Decline an offer."""
    state = await accept.office_decline(_principal(ctx), instance, offer_id, offer_epoch,
                                        reason)
    return {"ok": True, "state": state}


PROBE_HELLO = contract_refusals(office_hello)
EXECUTOR_TOOLS = tuple(contract_refusals(tool) for tool in (
    office_hello, office_report, office_wait, office_probe_result, office_state, office_accept,
    office_decline))
