"""Вход конструктора: черновик определения агента и задания, строгая проверка до записи.

Проверки совпадают с публичной схемой `docs/agent-def.schema.json` (Dot #8691): сервер не
«нормализует» вход молча — неканоничное значение отвергается так же, как схемой.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from vera_shared.hub.names import PROJECTS, valid_slug
from vera_shared.text_limits import MAX_TEXT_CHARS

App = Literal["vera", "sim"]
APPS: tuple[App, ...] = ("vera", "sim")
PRIORITIES = ("interactive", "batch")
MAX_PERSONA = MAX_TEXT_CHARS
MAX_PROMPT = MAX_TEXT_CHARS
MAX_CONNECTORS = 16
MAX_TOOLS = 20
AGENT_KEYS = frozenset({"name", "model", "app", "persona", "connectors", "active"})
ASSIGNMENT_KEYS = frozenset({"assignment_id", "prompt", "output_schema", "priority",
                             "deadline_s", "schedule"})

_ID = re.compile(r"[a-z][a-z0-9_-]{1,63}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}")
_TOOL = re.compile(r"[a-z0-9_]{1,64}")
_CRON_FIELD = re.compile(r"[0-9*/,-]+")
_TRIGGER = re.compile(r"on:[a-z][a-z0-9_.-]{1,60}")


class InvalidDraft(ValueError):
    pass


@dataclass(frozen=True)
class Connector:
    """Ссылка на право хаба (`проект` / `проект/апстрим`) и необязательный короткий список
    его инструментов. Секретов и вложенных структур нет: секреты живут в хабе."""
    grant: str
    tools: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentDraft:
    """active=False по умолчанию: включение требует проверки модели по каталогу брокера."""
    agent_def_id: str
    name: str
    model: str
    app: App
    persona: str | None = None
    connectors: tuple[Connector, ...] = ()
    active: bool = False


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
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise InvalidDraft(f"{what} must match {_ID.pattern}")
    return value


def check_grant(grant: Any) -> str:
    project, _, upstream = grant.partition("/") if isinstance(grant, str) else ("", "", "")
    if project not in PROJECTS or (upstream and not valid_slug(upstream)) or \
            grant.endswith("/"):
        raise InvalidDraft(f"connector grant {grant!r}: use project or project/upstream")
    return grant


def parse_connectors(raw: Any) -> tuple[Connector, ...]:
    if not isinstance(raw, list) or len(raw) > MAX_CONNECTORS:
        raise InvalidDraft(f"connectors must be a list of at most {MAX_CONNECTORS}")
    out: list[Connector] = []
    for item in raw:
        if not isinstance(item, Mapping) or not set(item) <= {"grant", "tools"}:
            raise InvalidDraft("connector must be {grant, tools?}")
        tools = item.get("tools", [])
        if not isinstance(tools, list) or len(tools) > MAX_TOOLS or not all(
                isinstance(t, str) and _TOOL.fullmatch(t) for t in tools):
            raise InvalidDraft(f"tools must be a list of at most {MAX_TOOLS} tool names")
        out.append(Connector(grant=check_grant(item.get("grant")), tools=tuple(tools)))
    if len({c.grant for c in out}) != len(out):
        raise InvalidDraft("connector grants must be unique")
    return tuple(out)


def check_agent(draft: AgentDraft) -> AgentDraft:
    check_id(draft.agent_def_id, "agent_def_id")
    if not isinstance(draft.name, str) or not draft.name.strip() or len(draft.name) > 128:
        raise InvalidDraft("name is required (≤128 chars)")
    if not isinstance(draft.model, str) or not _MODEL.fullmatch(draft.model):
        raise InvalidDraft("model must be a broker model id")
    if draft.app not in APPS:
        raise InvalidDraft(f"app must be one of {APPS}")
    if draft.persona is not None and (not isinstance(draft.persona, str)
                                      or len(draft.persona) > MAX_PERSONA):
        raise InvalidDraft(f"persona must be a string ≤{MAX_PERSONA} chars or null")
    if not isinstance(draft.active, bool):
        raise InvalidDraft("active must be a boolean")
    return draft


def check_schedule(schedule: Any) -> str | None:
    if schedule is None or (isinstance(schedule, str) and _TRIGGER.fullmatch(schedule)):
        return schedule
    fields = schedule.split(" ") if isinstance(schedule, str) else []
    if len(fields) == 5 and all(_CRON_FIELD.fullmatch(f) for f in fields):
        return schedule
    raise InvalidDraft("schedule must be a 5-field cron or on:<event>")


def check_assignment(draft: AssignmentDraft) -> AssignmentDraft:
    check_id(draft.assignment_id, "assignment_id")
    check_id(draft.agent_def_id, "agent_def_id")
    if not isinstance(draft.prompt, str) or not draft.prompt.strip() \
            or len(draft.prompt) > MAX_PROMPT:
        raise InvalidDraft(f"prompt is required (≤{MAX_PROMPT} chars)")
    if not isinstance(draft.output_schema, dict) or draft.output_schema.get("type") != "object":
        raise InvalidDraft("output_schema must be a JSON Schema with type=object")
    if draft.priority not in PRIORITIES:
        raise InvalidDraft(f"priority must be one of {PRIORITIES}")
    if not isinstance(draft.deadline_s, int) or isinstance(draft.deadline_s, bool) \
            or not 1 <= draft.deadline_s <= 86_400:
        raise InvalidDraft("deadline_s must be an integer within 1..86400")
    check_schedule(draft.schedule)
    return draft


def _closed(body: Mapping[str, Any], allowed: frozenset[str]) -> None:
    if unknown := set(body) - allowed:
        raise InvalidDraft(f"unknown fields: {sorted(unknown)}")


def agent_draft_from(agent_def_id: str, body: Mapping[str, Any]) -> AgentDraft:
    _closed(body, AGENT_KEYS)
    return check_agent(AgentDraft(
        agent_def_id=agent_def_id, name=body.get("name"), model=body.get("model"),  # type: ignore[arg-type]
        app=body.get("app"), persona=body.get("persona"),  # type: ignore[arg-type]
        connectors=parse_connectors(body.get("connectors", [])),
        active=body.get("active", False)))


def assignment_draft_from(agent_def_id: str, body: Mapping[str, Any]) -> AssignmentDraft:
    _closed(body, ASSIGNMENT_KEYS)
    return check_assignment(AssignmentDraft(
        assignment_id=body.get("assignment_id"), agent_def_id=agent_def_id,  # type: ignore[arg-type]
        prompt=body.get("prompt"), output_schema=body.get("output_schema"),  # type: ignore[arg-type]
        priority=body.get("priority", "batch"), deadline_s=body.get("deadline_s", 600),
        schedule=body.get("schedule")))
