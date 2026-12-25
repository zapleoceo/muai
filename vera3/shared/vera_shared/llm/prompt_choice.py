"""The choice between a saved prompt and a newer template in the code. Nothing changes until it is made."""
from __future__ import annotations

from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.llm import agent_registry as registry
from vera_shared.llm import prompt_history as history

Kind = Literal["tool", "role"]
Action = Literal["take", "keep", "undo"]
STORE = {"tool": registry.KIND, "role": registry.ROLE_KIND}


class NothingToUndo(LookupError):
    """The previous text was not recorded."""


async def _stored(db: AsyncSession, store: str, key: str) -> dict | None:
    row = await db.get(registry.Document, (store, key))
    return row.body if row else None


async def compare_prompt(kind: Kind, key: str) -> dict:
    """The saved text, the template it was edited from (None if unknown) and the template in the code."""
    store = STORE[kind]
    template = registry.template_of(store, key)
    async with get_session() as db:
        body = await _stored(db, store, key)
        base = await history.base_template(db, store, key, body.get("base")) if body else template
    return {"kind": kind, "id": key, "version": body["version"] if body else 0,
            "prompt": body["prompt"] if body else template, "base": base, "template": template,
            "template_sha": history.fingerprint(template), "template_state": history.template_state(body, template)}


async def choose_prompt(kind: Kind, key: str, action: Action, expected_version: int,
                        template_sha: str | None = None) -> str:
    """Take the template, keep the text against it, or restore the previous version. Returns the text."""
    store = STORE[kind]
    template = registry.template_of(store, key)
    current = history.fingerprint(template)
    if action != "undo" and template_sha != current:
        raise RuntimeError("Template changed")
    async with get_session() as db:
        body = await _stored(db, store, key)
        if body is None or body["version"] != expected_version:
            raise RuntimeError("Prompt changed")
        prompt, base = template if action == "take" else body["prompt"], current
        if action == "undo":
            before = await history.saved_version(db, store, key, expected_version - 1)
            if before is None:
                raise NothingToUndo(key)
            prompt, base = before.prompt, before.base
            if kind == "tool":
                registry.check_fields(key, prompt)
    await registry.save_version(store, key, prompt, expected_version, base=base, action=action)
    return prompt
