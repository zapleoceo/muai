"""Vera's broker agents. Only static instructions are editable; inputs are never stored here."""
from __future__ import annotations

from contextlib import nullcontext
from string import Formatter
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Document
from vera_shared.llm.templates_core import TEMPLATES as CORE
from vera_shared.llm.templates_dashboard import TEMPLATES as DASHBOARD
from vera_shared.llm.templates_graph import TEMPLATES as GRAPH
from vera_shared.llm.templates_search import TEMPLATES as SEARCH
from vera_shared.redact_view import redact_view

KIND = "broker_agent_prompt"
TEMPLATES = {**CORE, **DASHBOARD, **GRAPH, **SEARCH}
# Stable agent id -> display name, accounting workflow, explicitly selected queue.
CATALOG = {
    "dispatcher": ("Диспетчер", "server-dispatcher", "agent.office"),
    "legacy-dispatcher": ("Резервный диспетчер", "inbox-dispatch", None),
    "otk": ("ОТК", "office-qa", "agent.office.qa"),
    "pm": ("Менеджер проекта", "office.pm", "agent.office.pm"),
    "finance": ("Финансист", "financier", "agent.office"),
    "embedding": ("Поисковый индекс Веры", "embed", None),
    "studio": ("Студия", "vera-studio", None),
    "office_executor": ("Исполнитель Офиса", "office_executor", None),
    "media_transcribe": ("Расшифровка аудио", "media_voice", None),
    "media-vision": ("Анализ изображений", "media_vision", "agent.media-vision"),
    "triage": ("Разбор события", "triage", "agent.triage"),
    "triage-batch": ("Разбор группы событий", "triage", "agent.triage"),
    "claude-session": ("Разбор рабочей сессии", "claude_session", "agent.session-parser"),
    "claude-merge": ("Сведение частей сессии", "claude_session", None),
    "voice-session": ("Разбор разговора", "voice_session", None),
    "voice-merge": ("Сведение частей разговора", "voice_session", None),
    "telegram-react-draft": ("Черновики Telegram", "telegram_react_draft", None),
    "search": ("Поиск по памяти", "search", None),
    "search-quick": ("Быстрый ответ", "search", None),
    "agent-loop": ("Поиск с уточнениями", "agent_loop", None),
    "graph-clusters": ("Сообщества", "graph_clusters", None),
    "identity": ("Сопоставление людей", "identity", None),
    "pair-roles": ("Роли собеседников", "pair_roles", None),
    "rel-extract": ("Извлечение связей", "rel_extract", None),
    "rel-verify": ("Проверка связей", "rel_verify", None),
}
DYNAMIC = {"voice-session", "voice-merge", "claude-session", "claude-merge", "triage-batch", *GRAPH}


def _fields(template: str) -> list[str]:
    fields = []
    for _, name, spec, conversion in Formatter().parse(template):
        if name is not None:
            if not name.isidentifier() or spec or conversion:
                raise ValueError("Only simple placeholders are supported")
            fields.append(name)
    return sorted(fields)


def _entry(agent: str, body: dict | None) -> dict:
    name, workflow, queue = CATALOG[agent]
    default = TEMPLATES[agent]
    return {"id": agent, "name": name, "workflow": workflow, "queue": queue,
            "prompt": body["prompt"] if body else default, "version": body["version"] if body else 0,
            "fields": _fields(default) if agent in DYNAMIC else []}


async def list_agents() -> list[dict]:
    async with get_session() as db:
        rows = await db.execute(select(Document.id, Document.body).where(Document.kind == KIND))
        overrides = dict(rows.all())
    return [_entry(key, overrides.get(key)) for key in CATALOG]


async def get_agent(agent: str) -> dict:
    if agent not in CATALOG:
        raise KeyError(agent)
    async with get_session() as db:
        row = await db.get(Document, (KIND, agent))
        return _entry(agent, row.body if row else None)


async def save_prompt(agent: str, prompt: str, expected_version: int, *, session: AsyncSession | None = None) -> dict:
    original = _entry(agent, None)
    if type(expected_version) is not int or expected_version < 0:
        raise ValueError("Invalid version")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 20000 or "\0" in prompt:
        raise ValueError("Invalid prompt")
    if agent in DYNAMIC and _fields(prompt) != original["fields"]:
        raise ValueError("Required placeholders have changed")
    body = {"version": expected_version + 1, "prompt": prompt}
    async with (nullcontext(session) if session is not None else get_session()) as db:
        if not expected_version:
            insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
            stmt = insert(Document).values(kind=KIND, id=agent, body=body).on_conflict_do_nothing()
        else:
            stmt = update(Document).where(Document.kind == KIND, Document.id == agent,
                                          Document.body["version"].as_integer() == expected_version).values(body=body)
        if not await db.scalar(stmt.returning(Document.id)):
            raise RuntimeError("Prompt changed")
    return _entry(agent, body)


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
    entry = await get_agent(agent)
    labels = dict(payload.get("labels") or {})
    labels["prompt_version"] = str(entry["version"])
    if agent == "studio":
        labels.setdefault("agent", agent)
        labels["registry_agent"] = agent
        messages = [{"role": "system", "content": entry["prompt"]}, *messages]
    else:
        labels["agent"] = agent
        old, new = TEMPLATES[agent], entry["prompt"]
        if agent in DYNAMIC:
            fields = entry["fields"]
            values = template_vars or {}
            if not all(k in values for k in fields):
                raise ValueError("Missing agent context")
            old, new = old.format_map(values), new.format_map(values)
        if redact_input:
            old, new = redact_view(old), redact_view(new)
        messages = _replace_first(messages, old, new)
    return {**payload, "messages": messages, "labels": labels}
