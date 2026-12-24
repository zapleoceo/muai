"""Static, owner-editable prompt sources. No calls to models, message history or live payloads."""
from __future__ import annotations

import asyncio
import logging
from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import select
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.inbox.policy import AGENT_RULES_KIND
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND, inbox_project_key
from vera_shared.llm import agent_registry as registry
from vera_shared.office.agents import builder, repository
from vera_shared.office.agents.draft import agent_draft_from

from dashboard.console import agent_prompts, studio_broker
from dashboard.console.inbox import rules_editor as rules
from dashboard.console.studio_team import plans
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
_EXCLUDED = {"sim", "veranda"}
_AGENTS = {"dispatcher": "Диспетчер", "finance": "Финансист", "pm": "Руководитель проектов"}
EXTERNAL_PREFIXES = ("tool:sniffer:", "persona:")
_MISSING = "Промпт не найден."
_CONFLICT = "Инструкция изменилась. Проверьте новую версию перед одобрением."


def _item(key: str, label: str, text: str, rev: int | str) -> dict:
    return {"key": key, "kind": key.partition(":")[0], "label": label, "text": text, "rev": str(rev)}


def _registered(prefix: str, row: dict) -> dict:
    ident = row["id"]
    origin = "Sniffer" if prefix == "tool:sniffer" else "Вера"
    return _item(f"{prefix}:{ident}", f"{origin} · {row['name']}", row["prompt"], row["version"])


def _rule(key: str, label: str, current: dict, text: str) -> dict:
    # Existing editors keep one undo value and do not increment a version.
    rev = sha256(f"{key}\0{text}\0{current.get('previous')!r}".encode()).hexdigest()
    return _item(key, label, text, rev)


def _persona(row: dict) -> dict:
    return _item("persona:" + row["agent_def_id"], row["name"], row["persona"] or "", row["version"])


async def _inbox(roster: dict) -> list[dict]:
    common = (rules.COMMON_KIND, rules.COMMON_KEY)
    items = [_rule("rules:common", "Общие правила диспетчера", await st.find(*common) or {},
                   await rules.read_rules(common))]
    projects = {p["key"]: p["label"] for p in await rules.rule_projects()}
    agents = {**_AGENTS, **{key: row["name"] for key, row in roster.items()}}
    for kind, source, labels in (("project", PROJECT_RULES_KIND, projects), ("agent", AGENT_RULES_KIND, agents)):
        docs = {r["id"]: r for r in await st.rows(source)}
        for ident in sorted(labels.keys() | docs.keys()):
            if inbox_project_key(ident) in _EXCLUDED or inbox_project_key(ident) != ident:
                continue
            doc = docs.get(ident, {})
            items.append(_rule(f"{kind}:{ident}", labels.get(ident, ident), doc, doc.get("text", "")))
    return items


def _flow(plan: dict, index: int) -> dict:
    step = plan["steps"][index]
    label = f"{plan['title']} · шаг {index + 1} · {step['agent']}"
    return _item(f"plan:{plan['id']}:{index}", label, step["prompt"], plan["rev"])


async def _studio(roster: dict) -> list[dict]:
    from dashboard.console.department import routing

    items = []
    policies = {r["id"]: r for r in await st.rows("policy")}
    for key, row in roster.items():
        policy = policies.get(key, {})
        items.append(_persona(row))
        items.append(_item("policy:" + key, row["name"], policy.get("rules", ""), policy.get("rev", 0)))
    for duty in await st.rows(routing.DUTY):
        if duty["agent"] in roster:
            items.append(_item("duty:" + duty["id"], duty["title"], duty["prompt"], duty["rev"]))
    for plan in await st.rows("plan"):
        if not plan.get("archived"):
            items.extend(_flow(plan, i) for i, step in enumerate(plan["steps"]) if step["agent"] in roster)
    return items


async def _remote() -> list[dict]:
    if st._tx.get() is not None:
        raise HTTPException(409, "Проверяйте Sniffer вне транзакции Пульта.")
    try:
        rows = await asyncio.wait_for(agent_prompts._list("sniffer"), 8)
    except Exception:
        raise HTTPException(503, "Каталог Sniffer временно недоступен.") from None
    return [_registered("tool:sniffer", row) for row in rows]


async def _documents(kind: str = "") -> list[dict]:
    async with st._use() as db:
        rows = await repository.latest_defs(db, "vera")
        roster = {r.agent_def_id: {"agent_def_id": r.agent_def_id, "name": r.name,
                                   "persona": r.persona, "version": r.version}
                  for r in rows if inbox_project_key(r.agent_def_id) not in _EXCLUDED}
    items = []
    if kind in ("", "agent", "project", "rules"):
        items.extend(await _inbox(roster))
    if kind in ("", "duty", "policy", "persona", "plan"):
        items.extend(await _studio(roster))
    return items


async def list_prompts(local_only: bool = False) -> list[dict]:
    """The local catalogue remains available during an outage of the external runtime."""
    async with st._use() as db:
        rows = await db.execute(select(Item.kind, Item.id, Item.body).where(
            Item.kind.in_((registry.KIND, registry.ROLE_KIND))))
        overrides = {(kind, key): body for kind, key, body in rows}
    items = [_registered("tool:vera", registry._entry(key, overrides.get((registry.KIND, key))))
             for key in registry.CATALOG]
    items.extend(_registered("role:vera", registry._role(key, overrides.get((registry.ROLE_KIND, key))))
                 for key in registry.ROLES)
    items.extend(await _documents())
    if not local_only:
        try:
            items.extend(await _remote())
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            log.warning("Sniffer prompt catalogue unavailable")
    return sorted((i for i in items if i["text"].strip()), key=lambda item: item["key"])


async def get_prompt(key: str) -> dict:
    if not isinstance(key, str) or not key.partition(":")[0] or ":" not in key:
        raise HTTPException(404, _MISSING)
    if key.startswith("tool:sniffer:"):
        items = await _remote()
    elif key.startswith(("tool:vera:", "role:vera:")):
        prefix, _, ident = key.rpartition(":")
        if prefix == "tool:vera" and ident in registry.CATALOG:
            return _registered(prefix, registry._entry(ident, await st.find(registry.KIND, ident)))
        if prefix == "role:vera" and ident in registry.ROLES:
            return _registered(prefix, registry._role(ident, await st.find(registry.ROLE_KIND, ident)))
        raise HTTPException(404, _MISSING)
    else:
        items = await _documents(key.partition(":")[0])
    for item in items:
        if item["key"] == key:
            return item
    raise HTTPException(404, _MISSING)


async def _save_external(key: str, version: str, text: str) -> dict:
    if st._tx.get() is not None:
        raise HTTPException(409, "Внешняя проверка требует отдельного подтверждения результата.")
    if key.startswith("tool:sniffer:"):
        current = await get_prompt(key)
        if current["rev"] != version:
            raise HTTPException(409, _CONFLICT)
        update = agent_prompts.Update(project="sniffer", id=key.split(":")[2],
                                      prompt=text, expected_version=int(version))
        saved = await agent_prompts.save_update(update)
        result = _registered("tool:sniffer", saved)
    else:
        ident = key.removeprefix("persona:")
        if inbox_project_key(ident) in _EXCLUDED:
            raise HTTPException(404, _MISSING)
        row = await plans.current(ident)
        # The zone header is stored inside the persona and parsed by the Studio
        # editor. Do not let an instruction-only proposal change that field.
        original = row["persona"] or ""
        if original.startswith("Зона ответственности: "):
            header = original.partition("\n")[0] + "\n"
            if not text.startswith(header) or not text[len(header):].strip():
                raise HTTPException(422, "Сохраните строку зоны ответственности агента.")
        if str(row["version"]) != version:
            raise HTTPException(409, _CONFLICT)
        data = {k: row[k] for k in ("app", "model", "name", "connectors", "active")}
        draft = agent_draft_from(ident, {**data, "persona": text})
        catalog = await studio_broker.catalog() if row["active"] else None
        saved = await builder.save_agent_def(draft, expected_version=row["version"],
                                            changed_by="owner", catalog=catalog)
        result = _persona(saved)
    if result["text"] != text or result["rev"] != str(int(version) + 1):
        raise HTTPException(503, "Не удалось подтвердить сохранение инструкции.")
    return result


async def _edit_document(current: dict, text: str) -> dict:
    from dashboard.console.department import routing

    kind, ident, *path = current["key"].split(":")
    if kind in ("rules", "project", "agent"):
        if len(text) > 2000:
            raise ValueError
        doc = rules.rules_document(ident if kind == "project" else None, ident if kind == "agent" else None)
        await rules.save_rules(doc, text)
        return _rule(current["key"], current["label"], await st.require(*doc), text)

    # Only edit the approved field. Recreating a plan/duty would reschedule it,
    # rebind its pinned model versions or provision an event listener.
    target = routing.DUTY if kind == "duty" else kind
    body = await st.policy(ident) if kind == "policy" else await st.require(target, ident)
    if kind == "plan":
        index = int(path[0])
        steps = list(body["steps"])
        steps[index] = {**steps[index], "prompt": text}
        plans.Step.model_validate({k: val for k, val in steps[index].items() if k in plans.Step.model_fields})
        body["steps"] = steps
    elif kind == "duty":
        body["prompt"] = text
    elif kind == "policy":
        if len(text) > 3000:
            raise ValueError
        body["rules"] = text
    else:
        raise HTTPException(404, _MISSING)
    saved = await st.edit(target, ident, int(current["rev"]), body)
    return _item(current["key"], current["label"], text, saved["rev"])


async def save_prompt(key: str, expected_rev: str, text: str) -> dict:
    """Only the approval handler calls this. Local sources join its Studio transaction."""
    if not isinstance(key, str) or not isinstance(expected_rev, str):
        raise HTTPException(422, "Укажите промпт и его версию.")
    if not isinstance(text, str) or not text.strip() or len(text) > 20000 or "\0" in text:
        raise HTTPException(422, "Нужна непустая инструкция до 20 000 символов.")
    try:
        if key.startswith(EXTERNAL_PREFIXES):
            return await _save_external(key, expected_rev, text)
        async with st.atomic():
            current = await get_prompt(key)
            if current["rev"] != expected_rev:
                raise HTTPException(409, _CONFLICT)
            if current["kind"] in ("tool", "role"):
                prefix, _, ident = key.rpartition(":")
                save = registry.save_role if current["kind"] == "role" else registry.save_prompt
                async with st._use() as db:
                    try:
                        result = await save(ident, text, int(expected_rev), session=db)
                    except RuntimeError:
                        raise HTTPException(409, _CONFLICT) from None
                return _registered(prefix, result)
            return await _edit_document(current, text.strip())
    except builder.AgentVersionConflict:
        raise HTTPException(409, _CONFLICT) from None
    except ValueError:
        raise HTTPException(422, "Проверьте размер инструкции и обязательные переменные.") from None
