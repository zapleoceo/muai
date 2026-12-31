"""Vera's broker agents. Only static instructions are editable; inputs are never stored here."""
from __future__ import annotations

import time
from contextlib import nullcontext
from string import Formatter
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import outgoing_editor
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Document
from vera_shared.llm import prompt_history as history
from vera_shared.llm.employee_roles import ROLE_BY_TOOL, ROLES, reader_instruction
from vera_shared.llm.queue_route import KNOWLEDGE_FACTS_QUEUE
from vera_shared.llm.redact_boundary import MaskedText
from vera_shared.llm.templates_core import TEMPLATES as CORE
from vera_shared.llm.templates_dashboard import TEMPLATES as DASHBOARD
from vera_shared.llm.templates_executor import RULES
from vera_shared.llm.templates_graph import TEMPLATES as GRAPH
from vera_shared.llm.templates_search import TEMPLATES as SEARCH
from vera_shared.redact_view import redact_view

KIND = "broker_agent_prompt"
ROLE_KIND = "broker_employee_prompt"
INHERIT = "inherit"  # an ordinary edit keeps the template its text came from
TEMPLATES = {**CORE, **DASHBOARD, **GRAPH, **SEARCH, outgoing_editor.AGENT: outgoing_editor.STYLE}
# Stable agent id -> display name, accounting workflow, explicitly selected queue.
CATALOG = {
    outgoing_editor.AGENT: ("Редактура исходящих сообщений", "office.editor", None),
    "nightly-analyst": ("Ночной анализ замечаний", "office.nightly", "agent.office.nightly"),
    "draft": ("Составление и редактирование текста", "office.draft", None),
    "choose-tool": ("Выбор инструмента", "office.tool-choice", None),
    "translate": ("Перевод текста", "office.translate", None),
    "dispatcher": ("Диспетчер", "server-dispatcher", "agent.office"),
    "otk": ("ОТК", "office-qa", "agent.office.qa"),
    "pm": ("Менеджер проекта", "office.pm", "agent.office.pm"),
    "finance": ("Финансист", "financier", "agent.office.finance"),
    "embedding": ("Поисковый индекс Веры", "embed", None),
    "studio": ("Студия", "vera-studio", None),
    "office_executor": ("Исполнитель Офиса", "office_executor", None),
    "media_transcribe": ("Расшифровка аудио", "media_voice", None),
    "media-vision": ("Анализ изображений", "media_vision", "agent.media-vision"),
    "triage": ("Разбор события", "triage", "agent.triage"),
    "triage-batch": ("Разбор группы событий", "triage", "agent.triage"),
    "claude-session": ("Разбор рабочей сессии", "claude_session", "agent.session-parser"),
    "claude-merge": ("Сведение частей сессии", "claude_session", None),
    "voice-completeness": ("Полнота голосового поручения", "voice_command", None),
    "voice-session": ("Разбор разговора", "voice_session", None),
    "voice-merge": ("Сведение частей разговора", "voice_session", None),
    "telegram-react-draft": ("Черновики Telegram", "telegram_react_draft", None),
    "search": ("Поиск по памяти", "search", None),
    "search-quick": ("Быстрый ответ", "search", None),
    "agent-loop": ("Поиск с уточнениями", "agent_loop", None),
    "memory-judge": ("Сверка фактов памяти", "memory", "agent.memory"),
    "knowledge-facts": ("Факты из событий", "knowledge_facts", KNOWLEDGE_FACTS_QUEUE),
    "graph-clusters": ("Сообщества", "graph_clusters", None),
    "identity": ("Сопоставление людей", "identity", None),
    "pair-roles": ("Роли собеседников", "pair_roles", None),
    "rel-extract": ("Извлечение связей", "rel_extract", None),
    "rel-verify": ("Проверка связей", "rel_verify", None),
}
# Серверная идентичность владельца и операции: tool -> (operation_owner, operation).
# Отдельные метки, не заменяют agent/employee. Финансист и чужие операции остаются за своим владельцем.
OPERATIONS = {
    "dispatcher": ("dispatcher", "decision"),
    "triage": ("dispatcher", "triage"),
    "triage-batch": ("dispatcher", "triage-batch"),
}
DYNAMIC = {"voice-session", "voice-merge", "claude-session", "claude-merge", "triage-batch", *GRAPH}
# Рабочая запись агента (get_agent(runtime=True)) читалась из базы на каждый вызов модели.
# Теперь живёт в процессе столько секунд: правка в Пульте доходит до других процессов
# не позже этого срока, а в своём процессе — сразу (сохранение сбрасывает кэш).
RUNTIME_CACHE_TTL_S = 30.0
_runtime_cache: dict[str, tuple[float, dict]] = {}
_generation = 0  # растёт при сбросе: чтение, начатое до сохранения, не кладёт старую запись в кэш


def forget_agents() -> None:
    """Сбросить кэш рабочих записей агентов: после сохранения и в тестах."""
    global _generation
    _generation += 1
    _runtime_cache.clear()


def _fields(template: str) -> list[str]:
    fields = []
    for _, name, spec, conversion in Formatter().parse(template):
        if name is not None:
            if not name.isidentifier() or spec or conversion:
                raise ValueError("Only simple placeholders are supported")
            fields.append(name)
    return sorted(fields)


def template_of(kind: str, key: str) -> str:
    """The text in the code that a saved prompt replaces."""
    if kind == ROLE_KIND:
        return ROLES[key][1]
    return RULES[key][1] if key in RULES else TEMPLATES[key]


def _origin(body: dict | None, template: str) -> dict:
    # Every save with a fingerprint also records the text it replaced.
    return {"template_state": history.template_state(body, template), "can_undo": "base" in (body or {})}


def _entry(agent: str, body: dict | None) -> dict:
    name, workflow, queue = (RULES[agent][0], "office_executor", None) if agent in RULES else CATALOG[agent]
    default = template_of(KIND, agent)
    return {"id": agent, "name": name, "workflow": workflow, "queue": queue,
            "prompt": body["prompt"] if body else default, "version": body["version"] if body else 0,
            "fields": _fields(default) if agent in DYNAMIC else [], **_origin(body, default)}


async def list_agents() -> list[dict]:
    async with get_session() as db:
        rows = await db.execute(select(Document.id, Document.body).where(Document.kind == KIND))
        overrides = dict(rows.all())
    return [_entry(key, overrides.get(key)) for key in CATALOG]


async def list_rules() -> list[dict]:
    """Правила серверных разработчиков: не агенты, а части их задания. Всегда из базы."""
    async with get_session() as db:
        rows = await db.execute(select(Document.id, Document.body).where(
            Document.kind == KIND, Document.id.in_(tuple(RULES))))
        saved = dict(rows.all())
    return [_entry(key, saved.get(key)) for key in RULES]


def _role(key: str, body: dict | None) -> dict:
    name, default = ROLES[key]
    return {"id": key, "name": name, "prompt": body["prompt"] if body else default,
            "version": body["version"] if body else 0, **_origin(body, default)}


async def list_roles() -> list[dict]:
    async with get_session() as db:
        rows = await db.execute(select(Document.kind, Document.id, Document.body).where(
            Document.kind.in_((KIND, ROLE_KIND))))
        overrides = {(kind, key): body for kind, key, body in rows}
    return [
        {**_role(role, overrides.get((ROLE_KIND, role))),
         "tools": [_entry(tool, overrides.get((KIND, tool))) for tool, owner in ROLE_BY_TOOL.items() if owner == role]}
        for role in ROLES
    ]


def _compose(role: str, tool: str) -> str:
    return role + "\n\n" + tool if role else tool


async def save_combined(role: str, agent: str, text: str, role_version: int, tool_version: int,
                        *, shared_prefix: str | None = None) -> None:
    """Commit the editor's exact text. A changed shared prefix must be explicitly acknowledged."""
    if ROLE_BY_TOOL.get(agent) != role:
        raise KeyError(agent)
    async with get_session() as db:
        rows = await db.execute(select(Document.kind, Document.body).where(
            ((Document.kind == KIND) & (Document.id == agent))
            | ((Document.kind == ROLE_KIND) & (Document.id == role))).order_by(Document.kind).with_for_update())
        current = dict(rows.all())
        common = _role(role, current.get(ROLE_KIND))
        tool = _entry(agent, current.get(KIND))
        if role_version != common["version"] or tool_version != tool["version"]:
            raise RuntimeError("Prompt changed")
        prefix = common["prompt"]
        shared = list(ROLE_BY_TOOL.values()).count(role) > 1
        if shared_prefix is not None:
            if not shared or not shared_prefix.strip():
                raise ValueError("Invalid shared instruction")
            prefix = shared_prefix
        elif prefix and not text.startswith(prefix + "\n\n"):
            if shared:
                raise ValueError("Confirm the change to the shared instruction")
            # Keep an unambiguous role-only edit, otherwise allow a free-form replacement.
            suffix = "\n\n" + tool["prompt"]
            candidate = text.removesuffix(suffix)
            prefix = candidate if candidate.strip() and candidate != text else ""
        start = _compose(prefix, "")
        if not text.startswith(start):
            raise ValueError("Shared instruction must match the beginning of the prompt")
        template = text[len(start):]
        if prefix != common["prompt"]:
            await _save(ROLE_KIND, role, prefix, role_version, db, allow_empty=not shared)
        if template != tool["prompt"]:
            await save_prompt(agent, template, tool_version, session=db)
    forget_agents()  # общая сессия зафиксирована только здесь


def _runtime(tool: dict, role: dict) -> dict:
    # Broker accepts at most 20 decimal digits. Reserve the high 32 bits for the role.
    version = (role["version"] << 32) | tool["version"]
    owner, operation = OPERATIONS.get(tool["id"], (None, None))
    identity = {"operation_owner": owner, "operation": operation} if owner else {}
    return {**tool, **identity, "employee": role["id"], "employee_version": role["version"], "tool_version": tool["version"],
            "version": version, "prompt": reader_instruction(tool["id"], _compose(role["prompt"], tool["prompt"])),
            "role_prompt": role["prompt"], "tool_prompt": tool["prompt"]}


async def get_agent(agent: str, *, runtime: bool = False) -> dict:
    """Запись агента. `runtime` — готовая к отправке (роль + инструмент), из кэша процесса
    не старше RUNTIME_CACHE_TTL_S. Без `runtime` (редактор Пульта) — всегда из базы."""
    if agent not in CATALOG:
        raise KeyError(agent)
    if runtime and (hit := _runtime_cache.get(agent)) and time.monotonic() - hit[0] < RUNTIME_CACHE_TTL_S:
        return {**hit[1], "fields": list(hit[1]["fields"])}
    generation = _generation
    async with get_session() as db:
        if not runtime:
            row = await db.get(Document, (KIND, agent))
            return _entry(agent, row.body if row else None)
        role = ROLE_BY_TOOL[agent]
        # Include the current editorial style in the same snapshot as the role and tool.
        keys = (agent, outgoing_editor.AGENT) if agent in outgoing_editor.EMBED else (agent,)
        rows = await db.execute(select(Document.kind, Document.id, Document.body).where(
            ((Document.kind == KIND) & Document.id.in_(keys))
            | ((Document.kind == ROLE_KIND) & (Document.id == role))))
        stored = {(kind, key): body for kind, key, body in rows}
    entry = _runtime(_entry(agent, stored.get((KIND, agent))), _role(role, stored.get((ROLE_KIND, role))))
    if agent in outgoing_editor.EMBED:
        editor = stored.get((KIND, outgoing_editor.AGENT))
        entry["editor_style"] = editor["prompt"] if editor else outgoing_editor.STYLE
        entry["editor_version"] = editor["version"] if editor else 0
    if generation == _generation:
        _runtime_cache[agent] = (time.monotonic(), entry)
    return {**entry, "fields": list(entry["fields"])}


async def save_role(role: str, prompt: str, expected_version: int, *, session: AsyncSession | None = None) -> dict:
    if role not in ROLES:
        raise KeyError(role)
    return _role(role, await _save(ROLE_KIND, role, prompt, expected_version, session))


def check_fields(agent: str, prompt: str) -> None:
    if agent in DYNAMIC and (not isinstance(prompt, str) or _fields(prompt) != _fields(TEMPLATES[agent])):
        raise ValueError("Required placeholders have changed")


async def save_prompt(agent: str, prompt: str, expected_version: int, *, session: AsyncSession | None = None,
                      from_current: bool = False) -> dict:
    """from_current: the text was rebuilt on the template that is in the code now."""
    template = template_of(KIND, agent)
    check_fields(agent, prompt)
    origin = {"base": history.fingerprint(template)} if from_current else {}
    return _entry(agent, await _save(KIND, agent, prompt, expected_version, session, **origin))


async def save_version(kind: str, key: str, prompt: str, expected_version: int, *,
                       base: str | None, action: str) -> dict:
    """A version with an explicit origin: the owner's choice in prompt_choice."""
    return await _save(kind, key, prompt, expected_version, allow_empty=kind == ROLE_KIND, base=base, action=action)


async def _save(kind: str, agent: str, prompt: str, expected_version: int, session: AsyncSession | None = None, *,
                allow_empty: bool = False, base: str | None = INHERIT, action: str = "edit") -> dict:
    if type(expected_version) is not int or not 0 <= expected_version < 2**32 - 1:
        raise ValueError("Invalid version")
    if not isinstance(prompt, str) or (not allow_empty and not prompt.strip()) or len(prompt) > 20000 or "\0" in prompt:
        raise ValueError("Invalid prompt")
    template = template_of(kind, agent)
    async with (nullcontext(session) if session is not None else get_session()) as db:
        # Always the prompt row first, then its history: save_combined already holds the row here.
        stored = await db.scalar(select(Document.body).where(
            Document.kind == kind, Document.id == agent).with_for_update())
        if (stored["version"] if stored else 0) != expected_version:
            raise RuntimeError("Prompt changed")
        if base == INHERIT:
            base = history.inherited_base(stored, prompt, template)
        body = {"version": expected_version + 1, "prompt": prompt, "base": base}
        before = stored or {"version": 0, "prompt": template, "base": history.fingerprint(template)}
        await history.record(db, kind, agent, before, template, "before")
        await history.record(db, kind, agent, body, template, action)
        if not expected_version:
            insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
            stmt = insert(Document).values(kind=kind, id=agent, body=body).on_conflict_do_nothing()
        else:
            stmt = update(Document).where(Document.kind == kind, Document.id == agent,
                                          Document.body["version"].as_integer() == expected_version).values(body=body)
        if not await db.scalar(stmt.returning(Document.id)):
            raise RuntimeError("Prompt changed")
        forget_agents()
    # Ещё раз после своей сессии: чтение между записью и COMMIT могло положить старую версию.
    # Общую сессию save_combined фиксирует позже и сбрасывает кэш сам.
    forget_agents()
    return body


def _replace_first(messages: list[dict[str, Any]], old: str, new: str) -> list[dict[str, Any]]:
    """Replace the source template once. Never interpret a later message as instructions."""
    first, *history = messages
    content = first.get("content")
    parts = content if isinstance(content, list) else None
    text = parts[0].get("text") if parts and isinstance(parts[0], dict) else content
    if not isinstance(text, str) or not text.startswith((old, "## Цель\n" + old)):
        raise ValueError("Agent prompt is missing from the request")
    rendered = text.replace(old, new, 1)
    if parts:
        return [{**first, "content": [{**parts[0], "text": rendered}, *parts[1:]]}, *history]
    return [{**first, "content": rendered}, *history]


async def prepare_payload(agent: str, payload: dict, *,
                          template_vars: dict | None = None, redact_input: bool = False) -> dict:
    messages = payload.get("messages")
    if not isinstance(messages, list) or not any(
        msg.get("role") == "user" and str(msg.get("content") or "").strip() for msg in messages
    ):
        raise ValueError("A non-empty user task is required")
    entry = await get_agent(agent, runtime=True)
    labels = dict(payload.get("labels") or {})
    labels.pop("editor_version", None)
    first = messages[0].get("content")
    if (agent in outgoing_editor.EMBED and not payload.get("response_format")
            and isinstance(first, str) and messages[0].get("role") == "system"):
        default = outgoing_editor.EMBED[agent]
        marker = outgoing_editor.STYLE + " " + outgoing_editor.BOUNDARY
        if default or marker in first:
            style = entry["editor_style"]
            if redact_input:
                style = redact_view(style)
            content = first if marker in first else first + "\n\n" + default
            content = content.replace(marker, style + " " + outgoing_editor.BOUNDARY, 1)
            messages = [{**messages[0], "content": MaskedText(content) if isinstance(first, MaskedText) else content},
                        *messages[1:]]
            labels["editor_version"] = str(entry["editor_version"])
    labels["prompt_version"] = str(entry["version"])
    labels["office_runtime"] = "vera"
    labels["employee"] = entry["employee"]
    labels["employee_version"] = str(entry["employee_version"])
    labels["tool_version"] = str(entry["tool_version"])
    # Пара серверная: у dispatcher/triage/triage-batch вычисленные значения, у прочих агентов
    # одноимённые метки вызывающего удаляются.
    labels.pop("operation_owner", None)
    labels.pop("operation", None)
    if "operation_owner" in entry:
        labels["operation_owner"] = entry["operation_owner"]
        labels["operation"] = entry["operation"]
    if agent == "studio":
        labels.setdefault("agent", agent)
        labels["registry_agent"] = agent
        messages = [{"role": "system", "content": entry["prompt"]}, *messages]
    else:
        labels["agent"] = agent
        old, new, role = TEMPLATES[agent], entry["tool_prompt"], entry["role_prompt"]
        # The caller has masked the values and the client left the message alone: mask only the saved texts.
        ready = isinstance(messages[0].get("content"), MaskedText)
        if redact_input and ready:
            new, role = redact_view(new), redact_view(role)
        if agent in DYNAMIC:
            fields = entry["fields"]
            values = template_vars or {}
            if not all(k in values for k in fields):
                raise ValueError("Missing agent context")
            old, new = old.format_map(values), new.format_map(values)
        new = reader_instruction(agent, _compose(role, new))
        if redact_input and not ready:
            old, new = redact_view(old), redact_view(new)
        messages = _replace_first(messages, old, new)
    # AIbroker accepts eight labels. The low and high halves of prompt_version
    # already identify these revisions, even for an edited Studio persona.
    for redundant in ("tool_version", "employee_version"):
        if len(labels) > 8:
            labels.pop(redundant)
    return {**payload, "messages": messages, "labels": labels}
