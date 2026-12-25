"""Which code template a saved prompt was edited from, and the texts it replaced."""
from __future__ import annotations

from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_console import ConsolePromptHistoryRow as History


def fingerprint(template: str) -> str:
    return sha256(template.encode()).hexdigest()


def template_state(body: dict | None, template: str) -> str:
    """code: nothing saved. changed: the code moved on since the edit. unknown: saved before fingerprints."""
    if body is None:
        return "code"
    if body["prompt"] == template or body.get("base") == fingerprint(template):
        return "current"
    return "changed" if body.get("base") else "unknown"


def inherited_base(body: dict | None, prompt: str, template: str) -> str | None:
    """An ordinary edit keeps its origin, so saving a typo fix does not hide a newer template."""
    if body is None or template in (prompt, body["prompt"]):
        return fingerprint(template)
    return body.get("base")


async def record(db: AsyncSession, kind: str, key: str, body: dict, template: str, action: str) -> None:
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    base = body.get("base")
    await db.execute(insert(History).values(
        kind=kind, id=key, version=body["version"], prompt=body["prompt"], base=base,
        template=template if base == fingerprint(template) else None, action=action).on_conflict_do_nothing())


async def saved_version(db: AsyncSession, kind: str, key: str, version: int) -> History | None:
    return await db.get(History, (kind, key, version))


async def base_template(db: AsyncSession, kind: str, key: str, base: str | None) -> str | None:
    if not base:
        return None
    return await db.scalar(select(History.template).where(
        History.kind == kind, History.id == key, History.base == base, History.template.is_not(None)).limit(1))
