"""Явные отказы контракта исполнителя — наружу фиксированным кодом и текстом.

mcp 2.x показывает клиенту текст только у ToolError, остальное — «Error executing tool X».
Неожиданные ошибки получает `tool_boundary`: наружу идёт только номер, их текст может прийти из зависимостей
(Dot, room #8862). Клиенту нужны лишь эти отказы, чтобы решить «новый экземпляр / повторный
hello / выход / офер упущен»; они уходят кодом из REFUSALS, а не текстом исключения."""
from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import ParamSpec, TypeVar, get_args

from mcp.server.mcpserver.exceptions import ToolError
from vera_shared.office.outbound_message import SendRefused
from vera_shared.office.ports.executor import NoQuota, NotAllowed, OfferLost
from vera_shared.office.registry.access_contract import (
    AttestationRejected,
    RejectReason,
)
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.room.handoff import HandoffError
from vera_shared.room.jira_only import JiraOnly
from vera_shared.room.lease_check import StaleInstance
from vera_shared.room.lease_names import RegistrationConflict
from vera_shared.room.messages import MessageConflict, RequestTaskRequired
from vera_shared.room.owner_block import OwnerBlock
from vera_shared.room.questions import QuestionNotFound, QuestionState
from vera_shared.room.recovery import UnresolvedQuestion
from vera_shared.room.task_errors import (
    NoOpenRun,
    PersonalCard,
    StaleLease,
    TaskBusy,
    TaskNotFound,
)
from vera_shared.room.task_fields import InvalidDependsOn
from vera_shared.room.task_refs import InvalidRefs

P = ParamSpec("P")
R = TypeVar("R")


class ToolsDisabled(PermissionError):
    """Инструменты исполнителя не включены для принципала этого токена."""


class AccessToolsDisabled(ToolsDisabled):
    """Инструменты проб доступа к проекту (OFFICE_ACCESS_TOOLS) не включены для токена."""


REFUSALS: tuple[tuple[type[Exception], str], ...] = (
    (StaleInstance, "stale_instance: instance handle is stale. Проверь последний сохранённый instance "
                    "этой сессии. Не создавай повторную регистрацию под другим именем. "
                    "Если рабочего instance нет, вызови room_executor_register с прежней session "
                    "и своим ключом recovery без resume. Если ключа нет, "
                    "попроси владельца освободить имя сессии в Пульте. "
                    "Затем вызови room_executor_register с прежней session без resume."),
    (HelloRequired, "hello_required: call office_hello first"),
    (ToolsDisabled, "tools_disabled: office executor v2 — недоступен режим исполнителя v2. "
                    "Для входа в Офис используй room_executor_register, затем room_rules_ack "
                    "и room_executor_report. Если уже зарегистрирован, продолжай со своим instance."),
    (OfferLost, "offer_lost: the offer is no longer yours to accept"),
    (NotAllowed, "not_allowed: this executor may not take the task now"),
    (RegistrationConflict, "registration_conflict: имя или метка сессии уже заняты. Новая запись не создана. "
                           "Продолжай со своим instance. При переподключении вызови room_executor_register "
                           "с прежней session и своим последним instance в resume. "
                           "Если рабочего instance нет, передай свой ключ recovery без resume. "
                           "Если ключа нет или он не подошёл, попроси владельца освободить имя сессии в Пульте. "
                           "Для отдельного исполнителя выбери отдельные имя и метку."),
)
ACCESS_DISABLED = (
    "tools_disabled: office access — недоступна проверка рабочей папки проекта. "
    "Регистрация в Офисе проверяется отдельно. Если уже есть instance, используй его. "
    "Для первого входа вызови room_executor_register, затем room_rules_ack и room_executor_report. "
    "Для работы с папкой по-прежнему нужен подтверждённый доступ."
)
#: отказ пробы доступа к проекту — фиксированный код на каждую причину контракта
ACCESS_REFUSALS: dict[str, str] = {
    reason: f"access_rejected:{reason}" for reason in get_args(RejectReason)}
#: Отказы самой комнаты. Эти классы поднимает только vera_shared.room со своим текстом (номер
#: карточки, держатель, срок, пауза), поэтому текст уходит клиенту: без него занятая карточка,
#: пауза владельца и сбой сервера выглядели одинаково.
ROOM_REFUSALS: tuple[tuple[type[Exception], str], ...] = (
    (PersonalCard, "not_allowed"), (TaskBusy, "task_busy"), (StaleLease, "stale_lease"),
    (TaskNotFound, "task_not_found"),
    (HandoffError, "handoff_refused"), (OwnerBlock, "owner_block"),
    (QuestionNotFound, "question_not_found"), (QuestionState, "question_state"),
    (UnresolvedQuestion, "question_unresolved"), (MessageConflict, "message_conflict"),
    (RequestTaskRequired, "task_required"), (InvalidRefs, "invalid_refs"),
    (InvalidDependsOn, "invalid_depends_on"), (JiraOnly, "jira_only"),
    (SendRefused, "send_refused"), (NoOpenRun, "no_open_run"),
)
ROOM_TEXT_CHARS = 500
_ROOM_KINDS = tuple(kind for kind, _ in ROOM_REFUSALS)
_KINDS = (*(kind for kind, _ in REFUSALS), AttestationRejected)


def refusal_text(exc: Exception) -> str:
    if isinstance(exc, AttestationRejected):
        return ACCESS_REFUSALS.get(str(exc.reason), "access_rejected:unknown")
    if isinstance(exc, NoQuota):  # one of the fixed texts of batch_quota.REASONS
        return f"offer_refused: {exc}. The card stays in the queue"
    if isinstance(exc, AccessToolsDisabled):
        return ACCESS_DISABLED
    return next(text for kind, text in REFUSALS if isinstance(exc, kind))


def room_refusal_text(exc: Exception) -> str:
    code = next(code for kind, code in ROOM_REFUSALS if isinstance(exc, kind))
    detail = str(exc) or "открой карточку через room_task_open и передай её task_id"
    return f"{code}: {detail}"[:ROOM_TEXT_CHARS]


def known_refusal(exc: Exception) -> str | None:
    """The contract text of a listed refusal. StaleInstance is also a StaleLease, so the fixed codes go first."""
    if isinstance(exc, _KINDS):
        return refusal_text(exc)
    return room_refusal_text(exc) if isinstance(exc, _ROOM_KINDS) else None


def room_refusals(tool: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Внешняя обёртка инструментов комнаты: ловит и отказы допуска из require_executor."""
    @functools.wraps(tool)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await tool(*args, **kwargs)
        except _KINDS as exc:  # раньше комнатных: StaleInstance наследует StaleLease
            raise ToolError(refusal_text(exc)) from exc
        except _ROOM_KINDS as exc:
            raise ToolError(room_refusal_text(exc)) from exc
    return wrapper


def contract_refusals(tool: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    @functools.wraps(tool)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await tool(*args, **kwargs)
        except _KINDS as exc:
            raise ToolError(refusal_text(exc)) from exc
    return wrapper
