"""Вход конструктора: черновик определения агента и задания, проверка до записи."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from vera_shared.hub.names import HubNameError, normalize_allow

App = Literal["vera", "sim"]
APPS: tuple[App, ...] = ("vera", "sim")
PRIORITIES = ("interactive", "batch")
MAX_PERSONA = 20_000
MAX_PROMPT = 20_000

_ID = re.compile(r"[a-z][a-z0-9_-]{1,63}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}")
_CRON_FIELD = re.compile(r"[0-9*/,-]+")
_TRIGGER = re.compile(r"on:[a-z][a-z0-9_.-]{1,60}")
#: Ключи scope, похожие на секрет: секреты живут в хабе, конструктор их не хранит.
_SECRETISH = re.compile(r"secret|token|password|passwd|api[_-]?key|auth|credential|cookie",
                        re.IGNORECASE)


class InvalidDraft(ValueError):
    pass


@dataclass(frozen=True)
class AgentDraft:
    """connectors: право хаба → scope (необязательные уточнения без секретов)."""
    agent_def_id: str
    name: str
    model: str
    app: App
    persona: str | None = None
    connectors: dict[str, dict[str, Any]] = field(default_factory=dict)
    active: bool = True


@dataclass(frozen=True)
class AssignmentDraft:
    """schedule: cron из 5 полей или событие `on:<вид>`; None — только ручной запуск."""
    assignment_id: str
    agent_def_id: str
    prompt: str
    output_schema: dict[str, Any]
    priority: str = "batch"
    deadline_s: int = 600
    schedule: str | None = None


def check_id(value: str, what: str) -> str:
    if not _ID.fullmatch(value or ""):
        raise InvalidDraft(f"{what} must match {_ID.pattern}")
    return value


def _check_scope(connector: str, scope: dict[str, Any]) -> None:
    for key in scope:
        if _SECRETISH.search(str(key)):
            raise InvalidDraft(f"{connector}: scope key {key!r} looks like a secret; "
                               "secrets stay in the hub")


def clean_connectors(raw: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    try:
        names = normalize_allow(raw)
    except HubNameError as e:
        raise InvalidDraft(str(e)) from e
    lowered = {k.strip().lower(): v for k, v in raw.items()}
    out: dict[str, dict[str, Any]] = {}
    for name in names:
        scope = lowered.get(name) or {}
        if not isinstance(scope, dict):
            raise InvalidDraft(f"{name}: scope must be an object")
        _check_scope(name, scope)
        out[name] = scope
    return out


def check_agent(draft: AgentDraft) -> AgentDraft:
    check_id(draft.agent_def_id, "agent_def_id")
    if not draft.name.strip() or len(draft.name) > 128:
        raise InvalidDraft("name is required (≤128 chars)")
    if not _MODEL.fullmatch(draft.model or ""):
        raise InvalidDraft("model must be a broker model id")
    if draft.app not in APPS:
        raise InvalidDraft(f"app must be one of {APPS}")
    if draft.persona is not None and len(draft.persona) > MAX_PERSONA:
        raise InvalidDraft(f"persona is longer than {MAX_PERSONA} chars")
    return AgentDraft(agent_def_id=draft.agent_def_id, name=draft.name.strip(),
                      model=draft.model, app=draft.app, persona=draft.persona or None,
                      connectors=clean_connectors(draft.connectors), active=draft.active)


def check_schedule(schedule: str | None) -> str | None:
    if schedule is None or _TRIGGER.fullmatch(schedule):
        return schedule
    fields = schedule.split()
    if len(fields) == 5 and all(_CRON_FIELD.fullmatch(f) for f in fields):
        return schedule
    raise InvalidDraft("schedule must be a 5-field cron or on:<event>")


def check_assignment(draft: AssignmentDraft) -> AssignmentDraft:
    check_id(draft.assignment_id, "assignment_id")
    check_id(draft.agent_def_id, "agent_def_id")
    if not draft.prompt.strip() or len(draft.prompt) > MAX_PROMPT:
        raise InvalidDraft(f"prompt is required (≤{MAX_PROMPT} chars)")
    if not isinstance(draft.output_schema, dict) or draft.output_schema.get("type") != "object":
        raise InvalidDraft("output_schema must be a JSON Schema with type=object")
    if draft.priority not in PRIORITIES:
        raise InvalidDraft(f"priority must be one of {PRIORITIES}")
    if isinstance(draft.deadline_s, bool) or not 1 <= draft.deadline_s <= 86_400:
        raise InvalidDraft("deadline_s must be within 1..86400")
    check_schedule(draft.schedule)
    return draft


def agent_draft_from(agent_def_id: str, body: dict[str, Any]) -> AgentDraft:
    """Тело запроса пульта → черновик; типы проверяются здесь, смысл — в check_agent."""
    connectors = body.get("connectors") or {}
    persona = body.get("persona")
    if not isinstance(connectors, dict) or not (persona is None or isinstance(persona, str)):
        raise InvalidDraft("connectors must be an object, persona a string or null")
    return AgentDraft(agent_def_id=agent_def_id, name=str(body.get("name", "")),
                      model=str(body.get("model", "")), app=body.get("app"),  # type: ignore[arg-type]
                      persona=persona, connectors=connectors,
                      active=body.get("active", True) is not False)


def assignment_draft_from(agent_def_id: str, body: dict[str, Any]) -> AssignmentDraft:
    deadline = body.get("deadline_s", 600)
    if not isinstance(deadline, int) or isinstance(deadline, bool):
        raise InvalidDraft("deadline_s must be an integer")
    schedule = body.get("schedule")
    return AssignmentDraft(assignment_id=str(body.get("assignment_id", "")),
                           agent_def_id=agent_def_id, prompt=str(body.get("prompt", "")),
                           output_schema=body.get("output_schema"),  # type: ignore[arg-type]
                           priority=str(body.get("priority", "batch")), deadline_s=deadline,
                           schedule=None if schedule is None else str(schedule))
