"""Shared family register for authenticated Office contributors and the owner console."""
from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item

_Key = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
_Row = dict[str, Any]
_Tree = dict[str, list[_Row]]


class FamilyError(ValueError):
    """Safe for the API: never include personal data or validation inputs."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    id: _Key | None = None
    rev: int = Field(default=0, ge=0, le=2**53 - 1)
    notes: str = Field(default="", max_length=8000)


class Source(_Entry):
    title: str = Field(min_length=1, max_length=300)
    url: str = Field(default="", max_length=2048)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        if value:
            parts = urlsplit(value)
            if (parts.scheme not in ("https", "http") or not parts.hostname or parts.username is not None
                    or any(c.isspace() or c == chr(92) for c in value)):
                raise ValueError("invalid URL")
        return value


class _Evidence(_Entry):
    source_ids: list[_Key] = Field(default_factory=list, max_length=100)
    confidence: str = Field(default="", max_length=80)
    questions: str = Field(default="", max_length=4000)


class Person(_Evidence):
    name: str = Field(min_length=1, max_length=300)
    gender: Literal["unknown", "male", "female"] = "unknown"
    birth: str = Field(default="", max_length=100)
    death: str = Field(default="", max_length=100)
    place: str = Field(default="", max_length=300)


class Relation(_Evidence):
    from_id: _Key
    to_id: _Key
    kind: Literal["parent", "spouse", "sibling", "partner", "other"]


_TYPES = {"sources": Source, "people": Person, "relations": Relation}
_KINDS = {f"family_{key}": key for key in _TYPES}


async def _load(db: AsyncSession, *, write: bool = False) -> _Tree:
    if write and db.bind.dialect.name == "postgresql":
        # Across both services, serialize read/validate/write, including the first edge.
        await db.execute(text("SELECT pg_advisory_xact_lock(716522401125)"))
    result: _Tree = {k: [] for k in _TYPES}
    for kind, data in await db.execute(select(Item.kind, Item.body).where(Item.kind.in_(_KINDS)).order_by(Item.id)):
        result[_KINDS[kind]].append(data)
    return result


async def read_tree() -> _Tree:
    async with get_session() as db:
        return await _load(db)


def _validate_edge(row: _Row, tree: _Tree) -> None:
    a, b, kind = row["from_id"], row["to_id"], row["kind"]
    if a == b or not {a, b} <= {p["id"] for p in tree["people"]}:
        raise FamilyError("Выберите двух разных людей из дерева.")
    children: dict[str, list[str]] = {}
    for edge in tree["relations"]:
        if edge["id"] == row["id"] or edge["kind"] != kind:
            continue
        x, y = edge["from_id"], edge["to_id"]
        if (x, y) == (a, b) or (kind in ("spouse", "partner", "sibling") and (x, y) == (b, a)):
            raise FamilyError("Такая связь уже есть.", 409)
        children.setdefault(x, []).append(y)
    if kind != "parent":
        return
    pending, seen = [b], set()
    while pending:
        node = pending.pop()
        if node == a:
            raise FamilyError("Эта связь образует цикл между предками и потомками.")
        if node not in seen:
            seen.add(node)
            pending.extend(children.get(node, []))


def _prepare(kind: str, data: _Row, tree: _Tree) -> _Row:
    if kind not in _TYPES:
        raise FamilyError("Раздел не найден.", 404)
    try:
        row = _TYPES[kind].model_validate(data).model_dump()
    except ValidationError:
        raise FamilyError("Проверьте поля записи и длину текста.") from None
    refs = row.get("source_ids", [])
    if len(set(refs)) != len(refs) or not set(refs) <= {s["id"] for s in tree["sources"]}:
        raise FamilyError("Источники должны существовать и не повторяться.")
    if kind == "relations":
        _validate_edge(row, tree)
    return row


def _stamp(row: _Row, actor: str) -> _Row:
    if not actor or not actor.strip() or len(actor) > 128:
        raise FamilyError("Не указан исполнитель.")
    return {**row, "id": row["id"] or uuid4().hex, "rev": row["rev"] + 1,
            "actor": actor, "updated_at": datetime.now(UTC).isoformat()}


def _insert(db: AsyncSession, kind: str, row: _Row) -> None:
    db.add(Item(kind=f"family_{kind}", id=row["id"], body=row))


async def save(kind: str, data: _Row, *, actor: str, session: AsyncSession | None = None) -> _Row:
    async with (nullcontext(session) if session is not None else get_session()) as db:
        tree = await _load(db, write=True)
        row = _prepare(kind, data, tree)
        key = row["id"]
        old = await db.get(Item, (f"family_{kind}", key)) if key else None
        if key and old is None:
            raise FamilyError("Запись не найдена.", 404)
        if row["rev"] != (old.body["rev"] if old else 0):
            raise FamilyError("Запись уже изменилась. Обновите дерево и повторите правку.", 409)
        saved = _stamp(row, actor)
        if old:
            db.add(Item(kind="family_history", id=f"{kind}:{key}:{row['rev']}", body=old.body))
            old.body = saved
        else:
            _insert(db, kind, saved)
        await db.flush()
        return saved

def _import_id(origin: str, kind: str, key: str) -> str:
    if not isinstance(key, str) or not key.strip() or len(key) > 128:
        raise FamilyError("Нужен стабильный ключ каждой записи и ссылки.")
    return uuid5(NAMESPACE_URL, f"vera-family:{len(origin)}:{origin}:{kind}:{key}").hex


def _map_row(origin: str, kind: str, raw: _Row) -> _Row:
    if not isinstance(raw, dict) or "rev" in raw:
        raise FamilyError("Проверьте формат строки импорта.")
    row = {**raw, "id": _import_id(origin, kind, raw.get("id", ""))}
    if kind == "relations":
        for field in ("from_id", "to_id"):
            row[field] = _import_id(origin, "people", raw.get(field, ""))
    if "source_ids" in raw:
        if not isinstance(raw["source_ids"], list):
            raise FamilyError("Ожидается список ключей источников.")
        row["source_ids"] = [_import_id(origin, "sources", k) for k in raw["source_ids"]]
    return row


async def import_tree(tree: _Tree, *, actor: str, origin: str, apply: bool = False) -> _Row:
    """Add a stable snapshot in one transaction. Never overwrite edits or partly apply a conflict."""
    if (not isinstance(tree, dict) or not isinstance(origin, str) or not origin.strip()
            or set(tree) - _TYPES.keys() or not all(isinstance(rows, list) for rows in tree.values())
            or type(apply) is not bool):
        raise FamilyError("Проверьте формат дерева и ключ импорта.")
    async with get_session() as db:
        current = await _load(db, write=apply)
        additions = []
        unchanged = conflicts = 0
        for kind in _TYPES:
            existing = {row["id"]: row for row in current[kind]}
            seen: set[str] = set()
            for raw in tree.get(kind, []):
                row = _prepare(kind, _map_row(origin, kind, raw), current)
                key = row["id"]
                if key in seen:
                    raise FamilyError("Повтор ключа внутри файла.")
                seen.add(key)
                if key in existing:
                    if all(existing[key].get(k) == v for k, v in row.items() if k != "rev"):
                        unchanged += 1
                    else:
                        conflicts += 1
                    continue
                saved = _stamp(row, actor)
                current[kind].append(saved)
                additions.append((kind, saved))
        applied = apply and not conflicts
        if applied:
            for kind, item in additions:
                _insert(db, kind, item)
        return {"created": len(additions), "unchanged": unchanged, "conflicts": conflicts, "applied": applied}
