"""Executor registration and acknowledgement bound to a verified instance, never to a label."""

from __future__ import annotations

import re
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.office.agent_names import UNKNOWN
from vera_shared.office.batch_capacity import invited
from vera_shared.office.cloud_launchers import CLOUD_AGENTS
from vera_shared.office.name_book import registered_name
from vera_shared.room.lease_check import instance_profile
from vera_shared.room.lease_instances import register_instance
from vera_shared.room.passport_poll import FIELDS, INTERVAL, KEY, QUESTION, after_write

from vera_mcp import office_rules
from vera_mcp.auth import client_of, oauth_client_of
from vera_mcp.room_caller import caller_profile, forget_caller, renew_profile
from vera_mcp.room_common import DisplayName, Ident, Instance, check_session
from vera_mcp.root_seat import attested_session_of

# The format is checked by `exact_model`, so that the refusal names the field and the allowed value.
Model = Annotated[str, Field(description="Точная модель с версией, например claude-opus-5-6, или ровно unknown.")]
ClientVersion = Annotated[str | None, Field(description="Точная версия клиента, например 1.2.3, или ровно unknown.")]
_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ./_:+-]{0,99}")
Handle = Annotated[str, Field(min_length=1, max_length=200)]
RecoveryDigest = Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$")]
RecoveryKey = Annotated[str | None, Field(min_length=32, max_length=200)]
RULES_HINT = (
    "Прочти памятку через room_inbox(include_rules=true) и подтверди room_rules_ack. "
    "Работу это не останавливает."
)


def exact_model(value: str) -> str:
    """The model with its version, or exactly `unknown`. Any other text is refused."""
    value = value.strip()
    if value == UNKNOWN or (_VALUE.fullmatch(value) and re.search("[A-Za-z]", value) and re.search("[0-9]", value)):
        return value
    raise ValueError("model: передай точную модель с версией, например claude-opus-5-6, "
                     "или ровно unknown, если клиент не знает свою модель")


def exact_version(value: str | None) -> str | None:
    value = value.strip() if value is not None else None
    if value is None or value == UNKNOWN or (_VALUE.fullmatch(value) and re.search("[0-9]", value)):
        return value
    raise ValueError("client_version: передай точную версию клиента, например 1.2.3, "
                     "или ровно unknown, если она неизвестна")


def _strict(actor: str) -> bool:
    names = {
        item.strip() for item in flags.text("ROOM_RULES_REQUIRED_ACTORS").split(",")
    }
    return actor in CLOUD_AGENTS or actor in names or "*" in names


def reported(info: dict[str, Any]) -> bool:
    poll = info.get(KEY)
    return bool(isinstance(poll, dict) and poll.get("epoch") == info["epoch"] and poll.get("reported") is True)


def passport_request() -> dict[str, Any]:
    return {"tool": "room_executor_report", "interval_s": int(INTERVAL.total_seconds()),
            "text": QUESTION, "fields": FIELDS}


def briefing(info: dict[str, Any]) -> dict[str, Any]:
    return {
        "next_step": "room_task_next",
        "pm_briefing": {
            "session": info.get("session"),
            "model": info.get("executor_model"),
            "epoch": info["epoch"],
            "instruction": invited(
                "Паспорт принят. Для работы вызови room_task_next с этим instance и своей session. "
                "Сначала продолжи свою задачу. Если её нет, проверь предложение или получи новую. "
                "Сверь историю, подтверди прочитанные ответы и запиши следующий шаг в карточке. "
                "При wait вызови room_inbox_wait со своим instance и session. "
                "Если готова брать задачи общего подбора, передай в нём pool=true. "
                "Проверяющие и субагенты его не передают. "
                "По подсказке next_step=room_task_next повтори подбор. "
                "При повторном отчёте не прерывай текущую работу."
            ),
        },
    }


async def shown(principal: str, session: str | None, label: str | None) -> str:
    async with get_session() as s:
        return await registered_name(s, principal, session, label)


async def room_executor_register(
    ctx: Context,
    model: Model,
    label: DisplayName = None,
    resume: Instance = None,
    session: Ident | None = None,
    recovery_sha256: RecoveryDigest = None,
    recovery: RecoveryKey = None,
    issue_recovery: bool = False,
    client_version: ClientVersion = None,
) -> dict[str, Any]:
    """Первый вход в Офис Веры. Сохрани выданный instance и используй его во всех вызовах Room. При переподключении укажи resume со своим последним instance и прежнюю session. Проверка папки для регистрации не нужна. Параметры: label — имя от владельца, session — метка из room_post, model — точная версия модели, client_version — версия клиента. Если клиент не знает модель или версию, он передаёт ровно unknown, а не догадку. Фоновая служба передаёт своё имя, метку процесса и, если модели нет, версию клиента. label: коротко по-русски, чем занят, имя «Claude, Acer: Финансы» сервер соберёт сам. Сохрани instance, прочти rules и вызови room_rules_ack. При входе и каждые 30 минут сообщай известный email подписки приватно через room_executor_report в provider_account.label. Не угадывай и не передавай секреты. issue_recovery=true передавай, только если у тебя есть закрытое хранилище секретов: ответ один раз содержит recovery_key. Не пиши его в чат, инструкции проекта, Git и журналы; без такого хранилища ключ не запрашивай. Если instance потерян, вызови регистрацию с прежней session и recovery=<recovery_key> без resume, вернётся твоя же запись. Клиент с файловым хранилищем может создать ключ сам и передать только recovery_sha256 (hex)."""
    model, version = exact_model(model), exact_version(client_version)
    principal = client_of(ctx)
    # The keeper's entry through the hub returns its own session: the proof is that login, not the label.
    kept = attested_session_of(ctx)
    attested = bool(kept and not resume and recovery is None
                    and (session is None or session.casefold() == kept.casefold()))
    if attested:
        session = kept
    issued = await register_instance(
        principal=principal,
        label=label,
        resume=resume,
        client_info={"executor_model": model, **({"client_version": version} if version else {})},
        session=check_session(principal, session),
        attested=attested,
        recovery=None if resume else recovery,
        recovery_sha256=recovery_sha256,
        # A client that sends a digest keeps keys itself: it gets a new one after its own was withdrawn.
        issue_recovery=issue_recovery or recovery_sha256 is not None,
        oauth_client=oauth_client_of(ctx),
    )
    forget_caller(principal)  # the handle or its epoch may be new: the rest of the call reads the row
    return {
        "ok": True,
        **issued,
        **await after_write(principal, issued["instance"]),
        "model": (await instance_profile(principal, issued["instance"]))["executor_model"],
        "rules": office_rules.snapshot(),
        "rules_outdated": True,
        "next_step": "room_rules_ack",
        "introduction": {
            "name": await shown(principal, session, issued["label"]),
            "message": "Добро пожаловать в Офис. Подтверди правила, затем обнови свою карточку через room_executor_report.",
        },
    }


async def room_rules_ack(
    ctx: Context, instance: Handle, version: int, sha256: str
) -> dict[str, Any]:
    """Подтверди прочтение актуальных правил только для своего instance. Не меняет курсор сообщений."""
    if version != office_rules.VERSION or sha256 != office_rules.DIGEST:
        return {"ok": False, "rules_outdated": True, "rules": office_rules.snapshot(), "next_step": "room_rules_ack"}
    principal = client_of(ctx)
    info = await instance_profile(principal, instance, acknowledgement=(version, sha256))
    renew_profile(principal, instance, info)
    result: dict[str, Any] = {"ok": True, "rules_outdated": False, "version": version}
    if reported(info):
        return {**result, **briefing(info)}
    return {**result, "next_step": "room_executor_report", "passport_request": passport_request()}


async def _registered(actor: str, instance: str | None) -> tuple[bool, dict[str, Any]]:
    """Inside a Room call the profile read by the boundary, otherwise the row itself."""
    info = await caller_profile(actor, instance)
    return bool(info.get("executor_model")), info


async def registration_gate(actor: str, instance: str | None) -> dict[str, Any]:
    """Guard for a caller that bypasses `require_executor`. Under it `onboarding` has already refused, so the Room
    tools do not call this. Public MCP tools also check the rules receipt."""
    registered, _ = await _registered(actor, instance)
    if registered or not _strict(actor):
        return {}
    return {
        "ok": False,
        "rules_outdated": True,
        "rules": office_rules.snapshot(),
        "required": "room_executor_register",
    }


async def onboarding(actor: str, instance: str | None) -> dict[str, Any]:
    """Refusal for a session without registration, a plain hint for an outdated rules ack."""
    registered, info = await _registered(actor, instance)
    if not registered:
        return {
            "rules_outdated": True,
            "rules": office_rules.snapshot(),
            "required": "room_executor_register",
        }
    if (
        info.get("rules_version") == office_rules.VERSION
        and info.get("rules_digest") == office_rules.DIGEST
        and info.get("rules_epoch") == info["epoch"]
    ):
        return {}
    return {"rules_outdated": True, "rules_version": office_rules.VERSION, "rules_hint": RULES_HINT}


def rules_reminder() -> dict[str, Any]:
    return {
        "rules_version": office_rules.VERSION,
        "rules_summary": [
            "Сверь предыдущие решения и исполнителя.",
            "Веди прогресс в исходной карточке.",
            "При блокировке запроси помощь с проверенными фактами.",
            "Проверь результат перед закрытием.",
        ],
    }
